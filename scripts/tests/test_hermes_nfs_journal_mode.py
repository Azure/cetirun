# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pinned Hermes NFS SQLite journal_mode=delete regression; native cases use MEMORY_HERMES_SOURCE."""

from __future__ import annotations

import errno
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "app/cetirun-chart"
APPLY_HELPER = CHART / "agents/hermes/bootstrap/hermes-apply-config.py"
COMPAT_DIR = CHART / "agents/hermes/compat"
SQLITE_HELPER = COMPAT_DIR / "nfs_sqlite.py"
SQLITE_PATCHER = COMPAT_DIR / "apply_nfs_sqlite.py"
NATIVE_SOURCE = os.environ.get("MEMORY_HERMES_SOURCE")
if NATIVE_SOURCE and NATIVE_SOURCE not in sys.path:
    sys.path.insert(0, NATIVE_SOURCE)

try:
    import hermes_yaml as yaml
except ImportError:
    try:
        import yaml
    except ImportError:
        yaml = None


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _journal_mode(db_path: Path) -> str:
    conn = sqlite3.connect(str(db_path))
    try:
        return str(conn.execute("PRAGMA journal_mode").fetchone()[0]).strip().lower()
    finally:
        conn.close()


def _assert_delete_on_disk(test_case: unittest.TestCase, db_path: Path) -> None:
    hdr = db_path.read_bytes()[:20]
    test_case.assertEqual((hdr[18], hdr[19]), (1, 1), f"{db_path} header remained WAL")
    test_case.assertFalse(db_path.with_name(db_path.name + "-wal").exists())
    test_case.assertFalse(db_path.with_name(db_path.name + "-shm").exists())
    test_case.assertEqual(_journal_mode(db_path), "delete")


def _seed_wal_db(db_path: Path, label: str = "seed") -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).strip().lower()
        if mode != "wal":
            raise AssertionError(f"failed to seed WAL database at {db_path}: got {mode}")
        conn.execute("CREATE TABLE IF NOT EXISTS items (label TEXT)")
        conn.execute("INSERT INTO items VALUES (?)", (label,))
    finally:
        conn.close()


def _seed_real_stale_shm(db_path: Path, *, empty_wal: bool = False) -> Path:
    """Create a genuine SQLite WAL-index (-shm) sidecar beside an existing db_path."""
    ps_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        page_size = int(ps_conn.execute("PRAGMA page_size").fetchone()[0])
    finally:
        ps_conn.close()
    shm_dst = db_path.with_name(db_path.name + "-shm")
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_db = Path(tmp_dir) / "seed.db"
        writer = sqlite3.connect(str(tmp_db), isolation_level=None)
        try:
            writer.execute(f"PRAGMA page_size={page_size}")
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE t (v TEXT)")
            if not empty_wal:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("INSERT INTO t VALUES ('frame')")
                shutil.copy2(tmp_db.with_name("seed.db-shm"), shm_dst)
                return shm_dst
        finally:
            writer.close()
        ro = sqlite3.connect(f"file:{tmp_db}?mode=ro", uri=True)
        try:
            ro.execute("PRAGMA journal_mode").fetchone()
        finally:
            ro.close()
        shutil.copy2(tmp_db.with_name("seed.db-shm"), shm_dst)
    return shm_dst


def _other_process_can_exclusive_lock(db_path: Path) -> bool:
    probe = (
        "import sqlite3, sys\n"
        f"c = sqlite3.connect({str(db_path)!r}, timeout=0.0, isolation_level=None)\n"
        "try:\n"
        " c.execute('BEGIN EXCLUSIVE'); c.execute('ROLLBACK'); sys.exit(0)\n"
        "except sqlite3.OperationalError:\n"
        " sys.exit(1)\n"
        "finally:\n"
        " c.close()\n"
    )
    return subprocess.run([sys.executable, "-c", probe], check=False).returncode == 0


class NFSSQLiteCompatTests(unittest.TestCase):
    def setUp(self):
        self.helper = _load_module("test_nfs_sqlite", SQLITE_HELPER)

    def _make_home_fixture(self, root: Path) -> tuple[Path, Path, dict[str, str]]:
        home_dir = root / "agent-home"
        hermes_home = home_dir / ".hermes"
        hermes_home.mkdir(parents=True, exist_ok=True)
        env = {
            "HOME": str(home_dir),
            "HERMES_HOME": str(hermes_home),
            "CETIRUN_HERMES_NFS_HOME": "true",
        }
        return home_dir, hermes_home, env

    def test_patcher_rejects_unknown_upstream_source_for_all_targets(self):
        patcher = _load_module("test_apply_nfs_sqlite", SQLITE_PATCHER)
        for rel, _, _ in patcher.TARGETS:
            with self.subTest(target=rel), self.assertRaisesRegex(ValueError, "Unsupported Hermes .* source"):
                patcher.prepare_patch(rel, "unexpected upstream content\n")

    def test_prepare_imported_profile_converts_hermes_stores_and_ignores_plugin_backups(self):
        with tempfile.TemporaryDirectory() as directory:
            profile_root = Path(directory) / "staged"
            (profile_root / "cron").mkdir(parents=True)
            (profile_root / "memories").mkdir(parents=True)
            (profile_root / "plugin-data/demo").mkdir(parents=True)
            state_db = profile_root / "state.db"
            cron_exec = profile_root / "cron/executions.db"
            cron_deliv = profile_root / "cron/deliveries.db"
            cron_note = profile_root / "cron/notepad.db"
            user_backup = profile_root / "memories/backup.sqlite"
            plugin_ro_backup = profile_root / "plugin-data/demo/backup.sqlite"

            for db, label in (
                (state_db, "state"),
                (cron_exec, "exec"),
                (cron_deliv, "deliv"),
                (cron_note, "note"),
                (user_backup, "backup"),
                (plugin_ro_backup, "plugin-ro-backup"),
            ):
                _seed_wal_db(db, label)
            plugin_ro_backup.chmod(0o444)

            try:
                # Non-NFS: leaves all databases untouched.
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "", "HERMES_MANAGED_DIR": ""}):
                    self.assertEqual(self.helper.prepare_imported_profile_for_nfs(profile_root), [])
                self.assertEqual(state_db.read_bytes()[18], 2)

                # NFS enabled: converts Hermes + cron stores, ignores memories/backup.sqlite
                # and ignores read-only plugin-data/demo/backup.sqlite (plugin_db guards exact selected files).
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                    converted = self.helper.prepare_imported_profile_for_nfs(profile_root)
                self.assertEqual(
                    {p.relative_to(profile_root).as_posix() for p in converted},
                    {"state.db", "cron/executions.db", "cron/deliveries.db", "cron/notepad.db"},
                )
                for db, label in (
                    (state_db, "state"),
                    (cron_exec, "exec"),
                    (cron_deliv, "deliv"),
                    (cron_note, "note"),
                ):
                    _assert_delete_on_disk(self, db)
                    conn = sqlite3.connect(str(db))
                    try:
                        self.assertEqual(conn.execute("SELECT label FROM items").fetchall(), [(label,)])
                    finally:
                        conn.close()
                self.assertEqual(user_backup.read_bytes()[18], 2)
                self.assertEqual(plugin_ro_backup.read_bytes()[18], 2)
            finally:
                plugin_ro_backup.chmod(0o644)

    def test_prepare_imported_profile_rejects_readonly_wal_and_orphan_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # 1. Unconvertible WAL (read-only file) fails closed.
            bad_root = root / "bad-staged"
            bad_db = bad_root / "state.db"
            _seed_wal_db(bad_db, "ro")
            bad_db.chmod(0o444)
            try:
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                    with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                        self.helper.prepare_imported_profile_for_nfs(bad_root)
            finally:
                bad_db.chmod(0o644)

            # 2. Orphan WAL sidecar without state.db fails closed without deleting recovery files.
            orphan_missing = root / "orphan-missing"
            orphan_missing.mkdir()
            orphan_wal = orphan_missing / "state.db-wal"
            orphan_wal.write_bytes(b"recovery-wal-bytes")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    self.helper.prepare_imported_profile_for_nfs(orphan_missing)
            self.assertEqual(orphan_wal.read_bytes(), b"recovery-wal-bytes")

            # 3. Orphan WAL sidecar beside truncated/invalid state.db fails closed without deleting recovery files.
            orphan_invalid = root / "orphan-invalid"
            orphan_invalid.mkdir()
            (orphan_invalid / "state.db").write_bytes(b"truncated")
            orphan_invalid_wal = orphan_invalid / "state.db-wal"
            orphan_invalid_wal.write_bytes(b"recovery-wal-bytes-2")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    self.helper.prepare_imported_profile_for_nfs(orphan_invalid)
            self.assertEqual(orphan_invalid_wal.read_bytes(), b"recovery-wal-bytes-2")

    def test_exclusive_wal_conversion_cleans_stale_shm_and_preserves_fail_closed_guards(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            # 1. Hard-crashed WAL database with uncheckpointed -wal and -shm frames converts cleanly
            #    and preserves uncheckpointed rows even though EXCLUSIVE mode skips -shm internally.
            src_dir = root / "crash-src"
            src_dir.mkdir()
            src_db = src_dir / "state.db"
            writer = sqlite3.connect(str(src_db), isolation_level=None)
            try:
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE items (label TEXT)")
                writer.execute("INSERT INTO items VALUES ('uncheckpointed-crash-row')")
                crashed_dir = root / "crashed"
                crashed_dir.mkdir()
                for suffix in ("", "-wal", "-shm"):
                    candidate = src_dir / f"state.db{suffix}"
                    self.assertTrue(candidate.exists(), f"expected {candidate.name} while WAL writer is open")
                    shutil.copy2(candidate, crashed_dir / candidate.name)
            finally:
                writer.close()

            crashed_db = crashed_dir / "state.db"
            self.assertGreater(crashed_db.with_name("state.db-wal").stat().st_size, 0)
            self.assertGreater(crashed_db.with_name("state.db-shm").stat().st_size, 0)
            self.helper.convert_wal_database_to_delete(crashed_dir, crashed_db)
            _assert_delete_on_disk(self, crashed_db)
            verify_conn = sqlite3.connect(str(crashed_db))
            try:
                self.assertEqual(verify_conn.execute("SELECT label FROM items").fetchall(), [("uncheckpointed-crash-row",)])
            finally:
                verify_conn.close()

            # 2. Already-DELETE database with a leftover regular -shm file (e.g., interrupted prior switch)
            #    is cleaned under the exclusive OS lock instead of looping forever.
            stale_dir = root / "stale-shm"
            stale_dir.mkdir()
            stale_db = stale_dir / "state.db"
            conn = sqlite3.connect(str(stale_db), isolation_level=None)
            try:
                conn.execute("CREATE TABLE items (label TEXT)")
                conn.execute("INSERT INTO items VALUES ('already-delete')")
            finally:
                conn.close()
            _seed_real_stale_shm(stale_db)
            converted = self.helper.reconcile_databases(stale_dir, [stale_db])
            self.assertEqual(converted, [stale_db])
            _assert_delete_on_disk(self, stale_db)

            # 3. Symlink -shm fails closed without unlinking the symlink or its target.
            sym_dir = root / "symlink-shm"
            sym_dir.mkdir()
            sym_db = sym_dir / "state.db"
            _seed_wal_db(sym_db, "sym")
            victim = sym_dir / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            sym_shm = sym_db.with_name("state.db-shm")
            sym_shm.symlink_to(victim)
            with self.assertRaisesRegex(self.helper.RetainedWALError, "is a symlink"):
                self.helper.convert_wal_database_to_delete(sym_dir, sym_db)
            self.assertTrue(sym_shm.is_symlink())
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

            # 4. Read-only WAL database with -shm fails closed without removing -shm.
            ro_dir = root / "readonly-shm"
            ro_dir.mkdir()
            ro_db = ro_dir / "state.db"
            _seed_wal_db(ro_db, "ro")
            ro_probe = sqlite3.connect(f"file:{ro_db}?mode=ro", uri=True)
            try:
                ro_probe.execute("PRAGMA journal_mode").fetchone()
            finally:
                ro_probe.close()
            ro_shm = ro_db.with_name("state.db-shm")
            self.assertTrue(ro_shm.exists())
            ro_db.chmod(0o444)
            try:
                with self.assertRaises(self.helper.RetainedWALError):
                    self.helper.convert_wal_database_to_delete(ro_dir, ro_db)
                self.assertTrue(ro_shm.exists())
            finally:
                ro_db.chmod(0o644)

            # 5. Active concurrent WAL reader fails closed without touching -shm.
            live_dir = root / "active-reader"
            live_dir.mkdir()
            live_db = live_dir / "state.db"
            live_writer = sqlite3.connect(str(live_db), isolation_level=None)
            live_reader = None
            try:
                live_writer.execute("PRAGMA journal_mode=WAL")
                live_writer.execute("CREATE TABLE items (label TEXT)")
                live_writer.execute("INSERT INTO items VALUES ('live')")
                live_reader = sqlite3.connect(str(live_db), isolation_level=None)
                live_reader.execute("BEGIN")
                live_reader.execute("SELECT label FROM items").fetchall()
                live_shm = live_db.with_name("state.db-shm")
                self.assertTrue(live_shm.exists())
                with self.assertRaises(self.helper.RetainedWALError):
                    self.helper.convert_wal_database_to_delete(live_dir, live_db)
                self.assertTrue(live_shm.exists())
            finally:
                if live_reader is not None:
                    live_reader.execute("COMMIT")
                    live_reader.close()
                live_writer.close()

    def test_live_on_demand_store_recovers_stale_shm_and_respects_active_readers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            with mock.patch.dict(os.environ, env):
                # 1. DELETE-mode store with no -wal and a genuine stale -shm recovers under BEGIN EXCLUSIVE.
                with self.subTest(case="stale-shm-recovers"):
                    db = home_dir / "workspace/stale-live.db"
                    db.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        conn.execute("CREATE TABLE items (label TEXT)")
                        conn.execute("INSERT INTO items VALUES ('kept')")
                    finally:
                        conn.close()
                    _seed_real_stale_shm(db)
                    self.assertTrue(self.helper.is_wal_store_for_nfs(db))
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                    _assert_delete_on_disk(self, db)
                    check = sqlite3.connect(str(db))
                    try:
                        self.assertEqual(check.execute("SELECT label FROM items").fetchall(), [("kept",)])
                    finally:
                        check.close()

                # 2. Unconvertible -wal sidecar (e.g. non-regular directory) beside -shm fails closed
                #    without touching -shm, and orphan -shm without a DB fails closed preserving -shm.
                with self.subTest(case="unconvertible-wal-sidecar-fails-closed"):
                    db = home_dir / "workspace/orphan-wal-live.db"
                    conn = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        conn.execute("CREATE TABLE items (label TEXT)")
                    finally:
                        conn.close()
                    wal_dir = db.with_name("orphan-wal-live.db-wal")
                    wal_dir.mkdir()
                    shm = _seed_real_stale_shm(db)
                    with self.assertRaises(self.helper.RetainedWALError):
                        self.helper.ensure_store_delete_for_nfs(db)
                    self.assertTrue(wal_dir.is_dir())
                    self.assertTrue(shm.exists())

                with self.subTest(case="orphan-shm-without-db-fails-closed"):
                    missing_db = home_dir / "workspace/missing-live.db"
                    orphan_shm = missing_db.with_name("missing-live.db-shm")
                    orphan_shm.write_bytes(b"\x00" * 32768)
                    with self.assertRaisesRegex(self.helper.RetainedWALError, "orphan WAL sidecar"):
                        self.helper.ensure_store_delete_for_nfs(missing_db)
                    self.assertTrue(orphan_shm.exists())

                # 3. Active DELETE reader holding a read transaction blocks cleanup and preserves -shm.
                with self.subTest(case="active-db-reader-preserves-shm"):
                    db = home_dir / "workspace/active-reader-live.db"
                    conn = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        conn.execute("CREATE TABLE items (label TEXT)")
                        conn.execute("INSERT INTO items VALUES ('row')")
                    finally:
                        conn.close()
                    shm = _seed_real_stale_shm(db)
                    reader = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        reader.execute("BEGIN")
                        reader.execute("SELECT label FROM items").fetchall()
                        with self.assertRaises(self.helper.RetainedWALError):
                            self.helper.ensure_store_delete_for_nfs(db)
                        self.assertTrue(shm.exists())
                    finally:
                        reader.execute("COMMIT")
                        reader.close()

                # 4. Cross-process reader holding a POSIX shared lock on -shm (e.g. SQLite DMS byte 120)
                #    blocks cleanup without unlinking shared memory in use.
                if sys.platform == "linux":
                    with self.subTest(case="cross-process-shm-reader-preserves-shm"):
                        db = home_dir / "workspace/shm-locked-live.db"
                        conn = sqlite3.connect(str(db), isolation_level=None)
                        try:
                            conn.execute("CREATE TABLE items (label TEXT)")
                        finally:
                            conn.close()
                        shm = _seed_real_stale_shm(db)
                        locker = subprocess.Popen(
                            [
                                sys.executable,
                                "-c",
                                (
                                    "import fcntl, os, struct, sys; "
                                    "fd = os.open(sys.argv[1], os.O_RDONLY); "
                                    "fcntl.fcntl(fd, fcntl.F_SETLK, struct.pack('hhllhh', fcntl.F_RDLCK, os.SEEK_SET, 120, 1, 0, 0)); "
                                    "sys.stdout.write('LOCKED\\n'); sys.stdout.flush(); "
                                    "sys.stdin.read()"
                                ),
                                str(shm),
                            ],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        )
                        try:
                            self.assertEqual(locker.stdout.readline().strip(), "LOCKED")
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "in use by an active reader"):
                                self.helper.ensure_store_delete_for_nfs(db)
                            self.assertTrue(shm.exists())
                        finally:
                            locker.stdin.close()
                            locker.stdout.close()
                            locker.stderr.close()
                            locker.wait(timeout=5)
                        # Once the external reader releases -shm, recovery succeeds cleanly.
                        self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                        _assert_delete_on_disk(self, db)

                # 5. Symlink -shm fails closed without touching the symlink or its target.
                with self.subTest(case="symlink-shm-fails-closed"):
                    db = home_dir / "workspace/sym-live.db"
                    conn = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        conn.execute("CREATE TABLE items (label TEXT)")
                    finally:
                        conn.close()
                    victim = home_dir / "workspace/sym-victim.txt"
                    victim.write_text("keep", encoding="utf-8")
                    shm = db.with_name("sym-live.db-shm")
                    shm.symlink_to(victim)
                    with self.assertRaisesRegex(self.helper.RetainedWALError, "is a symlink"):
                        self.helper.ensure_store_delete_for_nfs(db)
                    self.assertTrue(shm.is_symlink())
                    self.assertEqual(victim.read_text(encoding="utf-8"), "keep")

    def test_stale_shm_cleanup_preserves_ambiguous_files_and_sqlite_databases(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True, exist_ok=True)

            def make_delete_db(name: str, *, page_size: int = 4096) -> Path:
                p = ws / name
                c = sqlite3.connect(str(p), isolation_level=None)
                try:
                    c.execute(f"PRAGMA page_size={page_size}")
                    c.execute("CREATE TABLE items (label TEXT)")
                    c.execute("INSERT INTO items VALUES (?)", (name,))
                finally:
                    c.close()
                return p

            with mock.patch.dict(os.environ, env):
                # 1. Another SQLite database at the -shm path (both <32KiB and exact 32KiB 8-page DB)
                #    is refused fail-closed and its committed rows remain intact on both live & quiescent paths.
                for label, pad_rows in (("small-sqlite-db", 1), ("32kib-sqlite-db", 40)):
                    with self.subTest(case=label):
                        db = make_delete_db(f"{label}.db")
                        other_db = db.with_name(f"{label}.db-shm")
                        oc = sqlite3.connect(str(other_db), isolation_level=None)
                        try:
                            oc.execute("CREATE TABLE secrets (k INTEGER PRIMARY KEY, v TEXT)")
                            for i in range(pad_rows):
                                oc.execute("INSERT INTO secrets VALUES (?, ?)", (i, "x" * 500))
                        finally:
                            oc.close()
                        if label == "32kib-sqlite-db":
                            # Grow to an exact 32768-byte multiple multi-page SQLite DB.
                            oc = sqlite3.connect(str(other_db), isolation_level=None)
                            try:
                                idx = pad_rows
                                while other_db.stat().st_size < 32768 or other_db.stat().st_size % 32768 != 0:
                                    oc.execute("INSERT INTO secrets VALUES (?, ?)", (idx, "y" * 500))
                                    idx += 1
                            finally:
                                oc.close()
                            self.assertGreaterEqual(other_db.stat().st_size, 32768)
                            self.assertEqual(other_db.stat().st_size % 32768, 0)
                        for fn in (
                            lambda p: self.helper.ensure_store_delete_for_nfs(p),
                            lambda p: self.helper.convert_wal_database_to_delete(ws, p),
                        ):
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "SQLite database|not a recognized SQLite WAL index"):
                                fn(db)
                        self.assertTrue(other_db.exists())
                        check = sqlite3.connect(str(other_db))
                        try:
                            self.assertEqual(check.execute("SELECT v FROM secrets WHERE k = 0").fetchone(), ("x" * 500,))
                        finally:
                            check.close()

                # 2. Ambiguous non-SQLite files (0-byte, non-32KiB text, 32KiB text, 32KiB all-zero,
                #    corrupted WAL-index checksum, mismatched page_size WAL-index) are preserved untouched.
                valid_8k_db = make_delete_db("ref-8k.db", page_size=8192)
                shm_8k_bytes = _seed_real_stale_shm(valid_8k_db).read_bytes()
                valid_8k_db.with_name("ref-8k.db-shm").unlink()

                valid_4k_db = make_delete_db("ref-4k.db", page_size=4096)
                bad_cksum_bytes = bytearray(_seed_real_stale_shm(valid_4k_db).read_bytes())
                valid_4k_db.with_name("ref-4k.db-shm").unlink()
                bad_cksum_bytes[40] ^= 0xFF
                bad_cksum_bytes[88] ^= 0xFF

                ambiguous_cases = (
                    ("zero-byte", b""),
                    ("short-text", b"user-important-notes\n"),
                    ("32kib-text", b"A" * 32768),
                    ("32kib-all-zero", b"\x00" * 32768),
                    ("mismatched-page-size-shm", shm_8k_bytes),
                    ("corrupt-checksum-shm", bytes(bad_cksum_bytes)),
                )
                for label, payload in ambiguous_cases:
                    with self.subTest(case=label):
                        db = make_delete_db(f"ambig-{label}.db")
                        shm = db.with_name(f"ambig-{label}.db-shm")
                        shm.write_bytes(payload)
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "not a recognized SQLite WAL index"):
                            self.helper.ensure_store_delete_for_nfs(db)
                        self.assertEqual(shm.read_bytes(), payload)

                # 3. Genuine stale WAL-index variants recover cleanly: empty-WAL (mode=ro),
                #    65536 page size (szPage=1), and torn write where hdr1 is zeroed while hdr2 is valid.
                with self.subTest(case="genuine-empty-wal-shm"):
                    db = make_delete_db("gen-empty.db")
                    _seed_real_stale_shm(db, empty_wal=True)
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                    _assert_delete_on_disk(self, db)

                with self.subTest(case="genuine-64k-page-size-shm"):
                    db = make_delete_db("gen-64k.db", page_size=65536)
                    _seed_real_stale_shm(db)
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                    _assert_delete_on_disk(self, db)

                with self.subTest(case="genuine-hdr2-only-shm"):
                    db = make_delete_db("gen-hdr2.db")
                    shm = _seed_real_stale_shm(db)
                    raw = bytearray(shm.read_bytes())
                    raw[:48] = b"\x00" * 48
                    shm.write_bytes(bytes(raw))
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                    _assert_delete_on_disk(self, db)

    def test_retained_wal_refuses_ambiguous_sidecars_before_open_and_preserves_live_sibling_locks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True, exist_ok=True)

            def make_32kib_sibling_db(path: Path, tag: str) -> bytes:
                conn = sqlite3.connect(str(path), isolation_level=None)
                try:
                    conn.execute("CREATE TABLE sib (id INTEGER PRIMARY KEY, body TEXT)")
                    idx = 0
                    while path.stat().st_size < 32768 or path.stat().st_size % 32768 != 0:
                        conn.execute("INSERT INTO sib VALUES (?, ?)", (idx, f"{tag}-{idx}-" + ("q" * 450)))
                        idx += 1
                finally:
                    conn.close()
                return path.read_bytes()

            with mock.patch.dict(os.environ, env):
                # 1. Retained WAL primary + closed sibling SQLite DB at -shm or -wal:
                #    conversion must refuse BEFORE SQLite opens primary (which would otherwise
                #    overwrite -shm or unlink -wal).
                for suffix in ("-shm", "-wal"):
                    with self.subTest(case=f"retained-wal-with-closed-sibling{suffix}"):
                        db = ws / f"wal-prim{suffix}.db"
                        _seed_wal_db(db, "primary-wal")
                        sibling = db.with_name(db.name + suffix)
                        before_bytes = make_32kib_sibling_db(sibling, f"sib{suffix}")
                        for fn in (
                            lambda p: self.helper.ensure_store_delete_for_nfs(p),
                            lambda p: self.helper.convert_wal_database_to_delete(ws, p),
                        ):
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "SQLite database"):
                                fn(db)
                        self.assertEqual(db.read_bytes()[18], 2)
                        self.assertEqual(sibling.read_bytes(), before_bytes)

                # 2. Retained WAL primary + arbitrary non-WAL file or bad-checksum -wal: refused untouched.
                for label, payload in (
                    ("short-wal-text", b"not-a-wal"),
                    ("large-wal-text", b"W" * 4096),
                    ("corrupt-wal-cksum", b"\x37\x7f\x06\x82\x00\x2d\xe2\x18\x00\x00\x10\x00" + b"\x00" * 20),
                ):
                    with self.subTest(case=label):
                        db = ws / f"wal-{label}.db"
                        _seed_wal_db(db, "primary-wal")
                        bad_wal = db.with_name(db.name + "-wal")
                        bad_wal.write_bytes(payload)
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "not a recognized SQLite WAL file"):
                            self.helper.ensure_store_delete_for_nfs(db)
                        self.assertEqual(bad_wal.read_bytes(), payload)

                # 3. Open sibling SQLite DB with an active BEGIN EXCLUSIVE transaction in this process
                #    at -shm or -wal (beside DELETE or WAL primary): refusing must preserve BOTH
                #    its contents and its POSIX exclusive lock on Linux.
                if sys.platform == "linux":
                    for primary_mode in ("delete", "wal"):
                        for suffix in ("-shm", "-wal"):
                            with self.subTest(case=f"live-lock-{primary_mode}{suffix}"):
                                db = ws / f"live-{primary_mode}{suffix}.db"
                                if primary_mode == "wal":
                                    _seed_wal_db(db, "prim-wal")
                                else:
                                    c = sqlite3.connect(str(db), isolation_level=None)
                                    try:
                                        c.execute("CREATE TABLE items (label TEXT)")
                                    finally:
                                        c.close()
                                sibling = db.with_name(db.name + suffix)
                                make_32kib_sibling_db(sibling, f"live-{primary_mode}{suffix}")
                                sib_conn = sqlite3.connect(str(sibling), isolation_level=None)
                                try:
                                    sib_conn.execute("BEGIN EXCLUSIVE")
                                    sib_conn.execute("INSERT INTO sib VALUES (99999, 'in-flight-txn')")
                                    self.assertFalse(_other_process_can_exclusive_lock(sibling))
                                    with self.assertRaisesRegex(self.helper.RetainedWALError, "currently open in this process"):
                                        self.helper.ensure_store_delete_for_nfs(db)
                                    # POSIX exclusive lock must remain intact after refusal!
                                    self.assertFalse(_other_process_can_exclusive_lock(sibling))
                                    sib_conn.execute("COMMIT")
                                finally:
                                    sib_conn.close()
                                check = sqlite3.connect(str(sibling))
                                try:
                                    self.assertEqual(
                                        check.execute("SELECT body FROM sib WHERE id = 99999").fetchone(),
                                        ("in-flight-txn",),
                                    )
                                finally:
                                    check.close()

                # 4. Positive control: genuine crashed WAL (-wal + -shm with uncheckpointed rows)
                #    still converts cleanly on live on-demand path and preserves all rows.
                with self.subTest(case="genuine-crashed-wal-live-recovery"):
                    src_dir = root / "gen-live-src"
                    src_dir.mkdir()
                    src_db = src_dir / "board.db"
                    w = sqlite3.connect(str(src_db), isolation_level=None)
                    try:
                        w.execute("PRAGMA journal_mode=WAL")
                        w.execute("PRAGMA wal_autocheckpoint=0")
                        w.execute("CREATE TABLE items (label TEXT)")
                        w.execute("INSERT INTO items VALUES ('genuine-wal-row')")
                        dst_db = ws / "genuine-live.db"
                        for sfx in ("", "-wal", "-shm"):
                            shutil.copy2(src_dir / f"board.db{sfx}", dst_db.with_name(dst_db.name + sfx))
                    finally:
                        w.close()
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(dst_db))
                    _assert_delete_on_disk(self, dst_db)
                    check = sqlite3.connect(str(dst_db))
                    try:
                        self.assertEqual(check.execute("SELECT label FROM items").fetchall(), [("genuine-wal-row",)])
                    finally:
                        check.close()

    def test_interrupted_shm_initialization_recovers_nondestructively_and_ambiguous_guidance_avoids_inplace_conversion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True, exist_ok=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            def make_crashed_wal_snapshot(prefix: str, *, page_size: int = 4096) -> tuple[bytes, bytes, bytes]:
                src_dir = root / f"snap-{prefix}"
                src_dir.mkdir(exist_ok=True)
                src_db = src_dir / "src.db"
                w = sqlite3.connect(str(src_db), isolation_level=None)
                try:
                    w.execute(f"PRAGMA page_size={page_size}")
                    w.execute("CREATE TABLE items (label TEXT)")
                    w.execute("PRAGMA journal_mode=WAL")
                    w.execute("PRAGMA wal_autocheckpoint=0")
                    w.execute("INSERT INTO items VALUES (?)", (f"recovered-{prefix}",))
                    return (
                        src_db.read_bytes(),
                        (src_dir / "src.db-wal").read_bytes(),
                        (src_dir / "src.db-shm").read_bytes(),
                    )
                finally:
                    w.close()

            db4k_bytes, wal4k_bytes, shm4k_bytes = make_crashed_wal_snapshot("4k", page_size=4096)
            self.assertGreater(len(wal4k_bytes), 32)
            self.assertEqual(len(shm4k_bytes), 32768)

            with mock.patch.dict(os.environ, env):
                # 1. Interrupted WAL-index initialization (0B, 4096B all-zero, 32768B all-zero,
                #    or valid region-0 + all-zero partial region-1) beside a genuine WAL recovers
                #    cleanly via both quiescent and live paths with zero row loss.
                interrupted_payloads = (
                    ("zero-byte", b""),
                    ("4k-all-zero", b"\x00" * 4096),
                    ("32k-all-zero", b"\x00" * 32768),
                    ("partial-second-region", shm4k_bytes + (b"\x00" * 8192)),
                )
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(ws, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    for label, shm_payload in interrupted_payloads:
                        with self.subTest(path=path_name, case=label):
                            db = ws / f"int-{path_name}-{label}.db"
                            db.write_bytes(db4k_bytes)
                            db.with_name(db.name + "-wal").write_bytes(wal4k_bytes)
                            db.with_name(db.name + "-shm").write_bytes(shm_payload)
                            # Probe (convert=False) must report WAL without mutating -shm or -wal.
                            self.assertTrue(self.helper.is_wal_store_for_nfs(db))
                            self.assertEqual(db.with_name(db.name + "-shm").read_bytes(), shm_payload)
                            self.assertEqual(db.with_name(db.name + "-wal").read_bytes(), wal4k_bytes)

                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            check = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(check.execute("SELECT label FROM items").fetchall(), [("recovered-4k",)])
                            finally:
                                check.close()

                # 2. Interrupted WAL-index init on a WAL-mode DB with absent -wal (interrupted before first write).
                for label, shm_payload in (("zero-no-wal", b""), ("4k-zero-no-wal", b"\x00" * 4096)):
                    with self.subTest(case=label):
                        db = ws / f"nowal-{label}.db"
                        _seed_wal_db(db, label)
                        db.with_name(db.name + "-shm").write_bytes(shm_payload)
                        self.assertTrue(self.helper.ensure_store_delete_for_nfs(db))
                        _assert_delete_on_disk(self, db)

                # 3. Non-destructive guarantee on conversion failure: read-only WAL DB leaves the
                #    short all-zero -shm and -wal completely unmodified on disk.
                with self.subTest(case="readonly-wal-leaves-interrupted-shm-untouched"):
                    ro_db = ws / "ro-interrupted.db"
                    ro_db.write_bytes(db4k_bytes)
                    ro_wal = ro_db.with_name(ro_db.name + "-wal")
                    ro_shm = ro_db.with_name(ro_db.name + "-shm")
                    ro_wal.write_bytes(wal4k_bytes)
                    ro_shm.write_bytes(b"\x00" * 4096)
                    ro_db.chmod(0o444)
                    try:
                        for fn in (
                            lambda p: self.helper.ensure_store_delete_for_nfs(p),
                            lambda p: self.helper.convert_wal_database_to_delete(ws, p),
                        ):
                            with self.assertRaises(self.helper.RetainedWALError):
                                fn(ro_db)
                            self.assertEqual(ro_shm.read_bytes(), b"\x00" * 4096)
                            self.assertEqual(ro_wal.read_bytes(), wal4k_bytes)
                    finally:
                        ro_db.chmod(0o644)

                # 4. Short non-zero files (text, non-zero byte in zero buffer, 4 KiB sibling SQLite DB,
                #    non-zero trailing partial region) are NOT treated as disposable even beside a
                #    genuine WAL: refused BEFORE SQLite opens DB, preserved untouched, and guidance
                #    does NOT recommend in-place sqlite3 conversion.
                small_sib_src = root / "small-sib.db"
                sc = sqlite3.connect(str(small_sib_src), isolation_level=None)
                try:
                    sc.execute("CREATE TABLE sib (v TEXT)")
                    sc.execute("INSERT INTO sib VALUES ('keep-short-sibling')")
                finally:
                    sc.close()
                small_sib_bytes = small_sib_src.read_bytes()
                self.assertLess(len(small_sib_bytes), 32768)

                for label, bad_shm in (
                    ("short-text", b"not-a-wal-index"),
                    ("single-nonzero-byte", (b"\x00" * 4095) + b"\x01"),
                    ("4k-sqlite-sibling-db", small_sib_bytes),
                    ("nonzero-second-region-tail", shm4k_bytes + (b"\x00" * 100) + b"X" + (b"\x00" * 100)),
                ):
                    with self.subTest(case=f"non-disposable-{label}"):
                        db = ws / f"keep-{label}.db"
                        db.write_bytes(db4k_bytes)
                        wal = db.with_name(db.name + "-wal")
                        shm = db.with_name(db.name + "-shm")
                        wal.write_bytes(wal4k_bytes)
                        shm.write_bytes(bad_shm)
                        for fn in (
                            lambda p: self.helper.ensure_store_delete_for_nfs(p),
                            lambda p: self.helper.convert_wal_database_to_delete(ws, p),
                        ):
                            with self.assertRaises(self.helper.RetainedWALError) as ctx:
                                fn(db)
                            assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(shm.read_bytes(), bad_shm)
                        self.assertEqual(wal.read_bytes(), wal4k_bytes)
                        self.assertEqual(db.read_bytes()[18], 2)

                # 5. Mismatched-page-size -wal beside an 8 KiB WAL DB + short zero -shm, AND orphaned
                #    genuine -wal beside a DELETE-mode DB: both refused untouched with safe guidance.
                with self.subTest(case="mismatched-wal-page-size-with-zero-shm"):
                    db8k = ws / "wal-8k.db"
                    c8 = sqlite3.connect(str(db8k), isolation_level=None)
                    try:
                        c8.execute("PRAGMA page_size=8192")
                        c8.execute("CREATE TABLE t (x INT)")
                        c8.execute("PRAGMA journal_mode=WAL")
                    finally:
                        c8.close()
                    wal8k = db8k.with_name(db8k.name + "-wal")
                    shm8k = db8k.with_name(db8k.name + "-shm")
                    wal8k.write_bytes(wal4k_bytes)
                    shm8k.write_bytes(b"\x00" * 4096)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(db8k)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(wal8k.read_bytes(), wal4k_bytes)
                    self.assertEqual(shm8k.read_bytes(), b"\x00" * 4096)

                with self.subTest(case="orphan-genuine-wal-beside-delete-db"):
                    del_db = ws / "del-with-orphan-wal.db"
                    cd = sqlite3.connect(str(del_db), isolation_level=None)
                    try:
                        cd.execute("CREATE TABLE t (x INT)")
                    finally:
                        cd.close()
                    orphan_wal = del_db.with_name(del_db.name + "-wal")
                    orphan_wal.write_bytes(wal4k_bytes)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(del_db)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(orphan_wal.read_bytes(), wal4k_bytes)

                # 6. Sibling SQLite DB at -wal also uses ambiguous guidance (never recommends in-place sqlite3).
                with self.subTest(case="sibling-db-at-wal-safe-guidance"):
                    db = ws / "wal-sibling-guidance.db"
                    _seed_wal_db(db, "primary")
                    sib_wal = db.with_name(db.name + "-wal")
                    sib_wal.write_bytes(small_sib_bytes)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.convert_wal_database_to_delete(ws, db)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(sib_wal.read_bytes(), small_sib_bytes)

    def test_native_shm_interruption_states_resumable_cleanup_check_only_journal_and_lock_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True, exist_ok=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            # Seed a multi-frame crashed WAL snapshot so aPgno/aHash has multiple real frames.
            src_dir = root / "snap-multi"
            src_dir.mkdir()
            src_db = src_dir / "src.db"
            w = sqlite3.connect(str(src_db), isolation_level=None)
            try:
                w.execute("PRAGMA page_size=4096")
                w.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
                w.execute("PRAGMA journal_mode=WAL")
                w.execute("PRAGMA wal_autocheckpoint=0")
                for i in range(6):
                    w.execute("INSERT INTO items VALUES (?, ?)", (i, f"frame-{i}-" + ("v" * 1800)))
                db_bytes = src_db.read_bytes()
                wal_bytes = (src_dir / "src.db-wal").read_bytes()
                shm_bytes = (src_dir / "src.db-shm").read_bytes()
            finally:
                w.close()

            ver_bytes = struct.pack("=I", 3007000)
            # 1a. Nonzero version prefix left by SQLite reattachment ftruncate(fd, 3) (+ zero extension).
            trunc_3b = ver_bytes[:3]
            trunc_4k_zero = ver_bytes[:3] + (b"\x00" * 4093)
            # 1b. walIndexRecover() populated aPgno + aHash while both WalIndexHdr copies are still zeroed.
            framemap_zero_hdr = bytearray(shm_bytes)
            framemap_zero_hdr[:96] = b"\x00" * 96
            # 1c. walIndexRecover() with hdr1 isInit=0 (unfinalized) and hdr2 zeroed.
            framemap_uninit_hdr = bytearray(shm_bytes)
            framemap_uninit_hdr[12] = 0
            framemap_uninit_hdr[48:96] = b"\x00" * 48
            # 1d. Negative: tampered frame map (corrupt pgno in aPgno[0]) must fail closed!
            tampered_framemap = bytearray(framemap_zero_hdr)
            struct.pack_into("=I", tampered_framemap, 136, 999999)

            with mock.patch.dict(os.environ, env):
                # 1. Native SQLite interruption states recover cleanly on BOTH quiescent and live paths.
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(ws, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    for label, shm_payload in (
                        ("reattach-3b-version-prefix", trunc_3b),
                        ("reattach-4k-version-prefix-zeros", trunc_4k_zero),
                        ("framemap-zero-headers", bytes(framemap_zero_hdr)),
                        ("framemap-uninit-hdr1", bytes(framemap_uninit_hdr)),
                    ):
                        with self.subTest(path=path_name, case=label):
                            db = ws / f"nat-{path_name}-{label}.db"
                            db.write_bytes(db_bytes)
                            db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                            db.with_name(db.name + "-shm").write_bytes(shm_payload)
                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            check = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(check.execute("SELECT COUNT(*) FROM items").fetchone()[0], 6)
                            finally:
                                check.close()

                # Tampered frame map and arbitrary 3-byte file must fail closed untouched.
                for label, bad_shm in (
                    ("tampered-framemap", bytes(tampered_framemap)),
                    ("arbitrary-3b-text", b"abc"),
                ):
                    with self.subTest(case=label):
                        db = ws / f"bad-{label}.db"
                        db.write_bytes(db_bytes)
                        db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                        shm = db.with_name(db.name + "-shm")
                        shm.write_bytes(bad_shm)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.ensure_store_delete_for_nfs(db)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(shm.read_bytes(), bad_shm)

                # 2. Resumable cleanup across interruption before/after -shm unlink:
                #    Because -shm is unlinked BEFORE PRAGMA journal_mode=DELETE, a simulated crash
                #    on _switch_open_connection_to_delete_only leaves the DB in WAL mode without -shm,
                #    and the next startup / on-demand open resumes cleanly to DELETE with zero data loss!
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(ws, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    with self.subTest(case=f"resumable-crash-after-unlink-{path_name}"):
                        db = ws / f"resume-{path_name}.db"
                        db.write_bytes(db_bytes)
                        db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                        db.with_name(db.name + "-shm").write_bytes(trunc_3b)

                        with mock.patch.object(
                            self.helper,
                            "_switch_open_connection_to_delete_only",
                            side_effect=RuntimeError("simulated-stop-after-unlink"),
                        ):
                            with self.assertRaises(self.helper.RetainedWALError):
                                convert_fn(db)
                        # After the simulated stop: -shm is already gone while DB is still WAL (resumable!).
                        self.assertFalse(db.with_name(db.name + "-shm").exists())
                        self.assertEqual(db.read_bytes()[18], 2)

                        # Next startup / on-demand open resumes cleanly to DELETE with all 6 rows intact.
                        convert_fn(db)
                        _assert_delete_on_disk(self, db)
                        check = sqlite3.connect(str(db))
                        try:
                            self.assertEqual(check.execute("SELECT COUNT(*) FROM items").fetchone()[0], 6)
                        finally:
                            check.close()

                # 3. check_only=True and early sidecar lstat failure use preservation-first advice.
                with self.subTest(case="check-only-ambiguous-vs-genuine-wal"):
                    del_db = ws / "chk-del-sibling.db"
                    c = sqlite3.connect(str(del_db), isolation_level=None)
                    try:
                        c.execute("CREATE TABLE t (x INT)")
                    finally:
                        c.close()
                    sib = del_db.with_name(del_db.name + "-shm")
                    sc = sqlite3.connect(str(sib), isolation_level=None)
                    try:
                        sc.execute("CREATE TABLE s (v TEXT)")
                        sc.execute("INSERT INTO s VALUES ('sibling-row')")
                    finally:
                        sc.close()
                    before_sib = sib.read_bytes()
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.reconcile_databases(ws, [del_db], check_only=True)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(sib.read_bytes(), before_sib)

                    # Genuine retained WAL DB with no ambiguous sidecar still reports WAL recovery advice.
                    wal_only = ws / "chk-genuine-wal.db"
                    _seed_wal_db(wal_only, "real-wal")
                    with self.assertRaisesRegex(self.helper.RetainedWALError, "wal_checkpoint\\(TRUNCATE\\)"):
                        self.helper.reconcile_databases(ws, [wal_only], check_only=True)

                with self.subTest(case="early-sidecar-lstat-failure-uses-preservation-advice"):
                    lstat_db = ws / "lstat-err.db"
                    _seed_wal_db(lstat_db, "lstat")
                    lstat_wal = Path(os.path.abspath(os.fspath(lstat_db.with_name(lstat_db.name + "-wal"))))
                    real_lstat = os.lstat

                    def fail_wal_lstat(p, *args, **kwargs):
                        if Path(os.path.abspath(os.fspath(p))) == lstat_wal:
                            raise PermissionError(13, "Permission denied")
                        return real_lstat(p, *args, **kwargs)

                    with mock.patch.object(self.helper.os, "lstat", side_effect=fail_wal_lstat):
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.ensure_store_delete_for_nfs(lstat_db)
                    assert_ambiguous_guidance(ctx.exception)

                # 4. Primary DB header read fails closed when unreadable/invalid alongside a nonempty -wal.
                with self.subTest(case="unreadable-primary-header-with-nonempty-wal-fails-closed"):
                    bad_prim = ws / "trunc-prim.db"
                    bad_prim.write_bytes(b"SHORT")
                    bad_prim_wal = bad_prim.with_name(bad_prim.name + "-wal")
                    bad_prim_wal.write_bytes(wal_bytes)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(bad_prim)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(bad_prim.read_bytes(), b"SHORT")
                    self.assertEqual(bad_prim_wal.read_bytes(), wal_bytes)

                    if os.geteuid() != 0:
                        unreadable = ws / "unreadable-prim.db"
                        unreadable.write_bytes(db_bytes)
                        unreadable_wal = unreadable.with_name(unreadable.name + "-wal")
                        unreadable_wal.write_bytes(wal_bytes)
                        unreadable.chmod(0o000)
                        try:
                            with self.assertRaises(self.helper.RetainedWALError) as ctx:
                                self.helper.ensure_store_delete_for_nfs(unreadable)
                            assert_ambiguous_guidance(ctx.exception)
                            self.assertEqual(unreadable_wal.read_bytes(), wal_bytes)
                        finally:
                            unreadable.chmod(0o644)

                # 5. Isolated subprocess inspection preserves live POSIX EXCLUSIVE locks on the primary DB
                #    even when primary is opened directly via raw sqlite3.connect() in the same process!
                if sys.platform == "linux":
                    with self.subTest(case="isolated-primary-header-read-preserves-primary-posix-lock"):
                        locked_db = ws / "locked-primary.db"
                        lc = sqlite3.connect(str(locked_db), isolation_level=None)
                        try:
                            lc.execute("PRAGMA journal_mode=DELETE")
                            lc.execute("CREATE TABLE t (x TEXT)")
                            lc.execute("INSERT INTO t VALUES ('initial')")
                            lc.execute("BEGIN EXCLUSIVE")
                            lc.execute("UPDATE t SET x = 'in-flight'")
                            self.assertFalse(_other_process_can_exclusive_lock(locked_db))
                            # Trigger pre-open inspection while primary holds BEGIN EXCLUSIVE (via a -journal on disk).
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(locked_db))
                            # Primary's POSIX exclusive lock MUST still be intact!
                            self.assertFalse(_other_process_can_exclusive_lock(locked_db))
                            lc.execute("COMMIT")
                        finally:
                            lc.close()

                # 6. Rollback -journal sibling DB preservation & plugin filename disjointness.
                with self.subTest(case="rollback-journal-sibling-preserved-and-sidecar-names-rejected"):
                    for bad_name in ("data.db-journal", "data.db-wal", "data.db-shm", "DATA.DB-JOURNAL"):
                        with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                            self.helper.validate_plugin_db_filename(bad_name)
                    self.assertEqual(self.helper.validate_plugin_db_filename("data.db"), "data.db")
                    self.assertEqual(self.helper.validate_plugin_db_filename("my-journal-store.db"), "my-journal-store.db")

                    j_prim = ws / "journal-prim.db"
                    jc = sqlite3.connect(str(j_prim), isolation_level=None)
                    try:
                        jc.execute("CREATE TABLE a (x INT)")
                    finally:
                        jc.close()
                    j_sib = j_prim.with_name(j_prim.name + "-journal")
                    jsc = sqlite3.connect(str(j_sib), isolation_level=None)
                    try:
                        jsc.execute("CREATE TABLE keep (v TEXT)")
                        jsc.execute("INSERT INTO keep VALUES ('do-not-overwrite-journal-sibling')")
                    finally:
                        jsc.close()
                    j_sib_before = j_sib.read_bytes()
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(j_prim)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(j_sib.read_bytes(), j_sib_before)

    def test_partial_region_copy_resumable_framemap_empty_journal_lazy_wal_and_shm_free_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            # Seed a multi-frame crashed WAL database (12 frames so multiple page numbers exist in aPgno/aHash).
            src = root / "src-region.db"
            c_src = sqlite3.connect(str(src), isolation_level=None)
            try:
                c_src.execute("PRAGMA journal_mode=WAL")
                c_src.execute("PRAGMA wal_autocheckpoint=0")
                c_src.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
                for i in range(12):
                    c_src.execute("INSERT INTO items VALUES (?, ?)", (i, f"row-{i}-" + ("v" * 2000)))
                db_bytes = src.read_bytes()
                wal_bytes = src.with_name(src.name + "-wal").read_bytes()
                shm_bytes = src.with_name(src.name + "-shm").read_bytes()
            finally:
                c_src.close()
            self.assertGreaterEqual(len(shm_bytes), 32768)

            # 1a. Interrupted private-region copy leaving ALL page numbers with ZERO hash slots copied.
            region_zero_hash = bytearray(shm_bytes[:32768])
            region_zero_hash[:96] = b"\x00" * 96
            region_zero_hash[16384:32768] = b"\x00" * 16384

            # 1b. Interrupted private-region copy midway through aHash (leaving several page numbers without hash slots).
            region_half_hash = bytearray(shm_bytes[:32768])
            region_half_hash[:96] = b"\x00" * 96
            region_half_hash[24576:32768] = b"\x00" * 8192

            # 1c. Negative: unrelated file with a single stray non-zero hash slot must fail closed untouched.
            region_stray_hash = bytearray(region_zero_hash)
            struct.pack_into("=H", region_stray_hash, 16384, 777)

            with mock.patch.dict(os.environ, env):
                # 1. Partial region copies recover on BOTH startup and live paths; stray hash fails closed.
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(ws, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    for label, shm_payload in (
                        ("zero-hash-slots", bytes(region_zero_hash)),
                        ("half-hash-slots", bytes(region_half_hash)),
                    ):
                        with self.subTest(path=path_name, case=label):
                            db = ws / f"copy-{path_name}-{label}.db"
                            db.write_bytes(db_bytes)
                            db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                            db.with_name(db.name + "-shm").write_bytes(shm_payload)
                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            chk = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 12)
                            finally:
                                chk.close()

                with self.subTest(case="stray-hash-entry-fails-closed"):
                    db = ws / "bad-stray-hash.db"
                    db.write_bytes(db_bytes)
                    db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                    shm = db.with_name(db.name + "-shm")
                    shm.write_bytes(bytes(region_stray_hash))
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(db)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(shm.read_bytes(), bytes(region_stray_hash))

                # 2. Populated frame-map cleanup is resumable across interruption before AND after TRUNCATE:
                #    -shm is unlinked BEFORE wal_checkpoint(TRUNCATE), so stopping at either checkpoint or
                #    DELETE switch leaves zero unverifiable -shm files and resumes cleanly on both paths.
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(ws, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    for fail_hook in ("_checkpoint_open_connection_only", "_switch_open_connection_to_delete_only"):
                        with self.subTest(path=path_name, stop_at=fail_hook):
                            db = ws / f"resumable-fmap-{path_name}-{fail_hook}.db"
                            db.write_bytes(db_bytes)
                            db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                            db.with_name(db.name + "-shm").write_bytes(bytes(region_half_hash))
                            with mock.patch.object(
                                self.helper, fail_hook, side_effect=RuntimeError(f"stop-at-{fail_hook}")
                            ):
                                with self.assertRaises(self.helper.RetainedWALError):
                                    convert_fn(db)
                            # -shm is already gone before TRUNCATE ran; DB is still WAL and 100% resumable.
                            self.assertFalse(db.with_name(db.name + "-shm").exists())
                            self.assertEqual(db.read_bytes()[18], 2)
                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            chk = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 12)
                            finally:
                                chk.close()

                # 3. check_only on WAL primary with ONLY a -journal sibling DB AND primary read/lookup errors
                #    during discovery all emit preservation-first advice (never in-place sqlite3 conversion).
                with self.subTest(case="check-only-wal-with-journal-sibling"):
                    wal_j = ws / "wal-only-journal.db"
                    _seed_wal_db(wal_j, "wal-primary")
                    self.assertFalse(wal_j.with_name(wal_j.name + "-wal").exists())
                    self.assertFalse(wal_j.with_name(wal_j.name + "-shm").exists())
                    j_sib = wal_j.with_name(wal_j.name + "-journal")
                    sc = sqlite3.connect(str(j_sib), isolation_level=None)
                    try:
                        sc.execute("CREATE TABLE keep (v TEXT)")
                        sc.execute("INSERT INTO keep VALUES ('journal-sibling')")
                    finally:
                        sc.close()
                    before = j_sib.read_bytes()
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.reconcile_databases(ws, [wal_j], check_only=True)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(j_sib.read_bytes(), before)

                with self.subTest(case="discovery-primary-lookup-and-read-errors-preserve-set"):
                    disc_db = ws / "discovery-err.db"
                    _seed_wal_db(disc_db, "disc")
                    disc_abs = Path(os.path.abspath(os.fspath(disc_db)))
                    real_lstat = os.lstat

                    def fail_primary_lstat(p, *args, **kwargs):
                        if Path(os.path.abspath(os.fspath(p))) == disc_abs:
                            raise PermissionError(13, "Permission denied")
                        return real_lstat(p, *args, **kwargs)

                    with mock.patch.object(self.helper.os, "lstat", side_effect=fail_primary_lstat):
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.resolve_database(ws, ws, Path("discovery-err.db"))
                    assert_ambiguous_guidance(ctx.exception)

                    if os.geteuid() != 0:
                        disc_db.chmod(0o000)
                        try:
                            with self.assertRaises(self.helper.RetainedWALError) as ctx:
                                self.helper.reconcile_databases(ws, [disc_db], check_only=True)
                            assert_ambiguous_guidance(ctx.exception)
                        finally:
                            disc_db.chmod(0o644)

                # 4. Workspace file starting with 28 (or 512) zero bytes at <db>-journal is rejected untouched,
                #    and validate_sqlite_store_path rejects companion suffixes (including via symlinks).
                with self.subTest(case="zero-prefixed-workspace-file-at-journal-preserved"):
                    del_db = ws / "workspace-zero-j.db"
                    dc = sqlite3.connect(str(del_db), isolation_level=None)
                    try:
                        dc.execute("PRAGMA journal_mode=DELETE")
                        dc.execute("CREATE TABLE t (x INT)")
                    finally:
                        dc.close()
                    for label, payload in (
                        ("28-zeros-plus-data", (b"\x00" * 28) + b"user-workspace-payload"),
                        ("512-zeros-only", b"\x00" * 512),
                        ("short-16-zeros", b"\x00" * 16),
                    ):
                        jp = del_db.with_name(del_db.name + "-journal")
                        jp.write_bytes(payload)
                        try:
                            with self.assertRaises(self.helper.RetainedWALError) as ctx:
                                self.helper.ensure_store_delete_for_nfs(del_db)
                            assert_ambiguous_guidance(ctx.exception)
                            self.assertEqual(jp.read_bytes(), payload)
                        finally:
                            jp.unlink(missing_ok=True)

                    for bad in ("board.db-journal", "board.db-wal", "board.db-shm", "BOARD.DB-JOURNAL"):
                        with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                            self.helper.validate_sqlite_store_path(ws / bad)
                    sym_to_j = ws / "board-alias.db"
                    sym_to_j.symlink_to(ws / "other.db-journal")
                    with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                        self.helper.validate_sqlite_store_path(sym_to_j)

                # 5. Empty 0-byte primary + genuine initial-transaction rollback journal recovers cleanly
                #    under exclusive lock on BOTH startup and live paths, while rejecting unverified WAL/siblings.
                with self.subTest(case="empty-primary-with-genuine-initial-rollback-journal"):
                    # Capture genuine synced + spilled initial-transaction hot journal from SQLite.
                    seed_empty = root / "seed-empty.db"
                    ce = sqlite3.connect(str(seed_empty), isolation_level=None)
                    try:
                        ce.execute("PRAGMA journal_mode=DELETE")
                        ce.execute("PRAGMA cache_size=2")
                        ce.execute("BEGIN EXCLUSIVE")
                        ce.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
                        for i in range(40):
                            ce.execute("INSERT INTO t VALUES (?, ?)", (i, "x" * 2000))
                        synced_empty_journal = seed_empty.with_name(seed_empty.name + "-journal").read_bytes()
                        ce.execute("ROLLBACK")
                    finally:
                        ce.close()
                    presync_empty_journal = (b"\x00" * 8) + synced_empty_journal[8:512]

                    for label, jbytes in (
                        ("synced-initial-journal", synced_empty_journal),
                        ("presync-initial-journal", presync_empty_journal),
                    ):
                        # check_only passes on genuine DELETE initial-transaction pair
                        chk_db = ws / f"empty-chk-{label}.db"
                        chk_db.write_bytes(b"")
                        chk_db.with_name(chk_db.name + "-journal").write_bytes(jbytes)
                        self.assertEqual(self.helper.reconcile_databases(ws, [chk_db], check_only=True), [])

                        # Startup reconcile recovers under exclusive lock and removes hot -journal
                        start_db = ws / f"empty-start-{label}.db"
                        start_db.write_bytes(b"")
                        start_j = start_db.with_name(start_db.name + "-journal")
                        start_j.write_bytes(jbytes)
                        self.assertEqual(self.helper.reconcile_databases(ws, [start_db], check_only=False), [])
                        self.assertFalse(start_j.exists())

                        # Live on-demand opener recovers under exclusive lock and removes hot -journal
                        live_db = ws / f"empty-live-{label}.db"
                        live_db.write_bytes(b"")
                        live_j = live_db.with_name(live_db.name + "-journal")
                        live_j.write_bytes(jbytes)
                        self.assertFalse(self.helper.ensure_store_delete_for_nfs(live_db))
                        self.assertFalse(live_j.exists())

                    # Negative cases on 0-byte primary: -wal, -shm, sibling DB at -journal, 28-zero file,
                    # and journal with init_db_size > 0 all fail closed untouched.
                    nonzero_init_j = bytearray(synced_empty_journal[:512])
                    struct.pack_into(">I", nonzero_init_j, 16, 3)  # init_db_size = 3 != 0
                    for bad_label, suffix, payload in (
                        ("empty-with-wal", "-wal", wal_bytes),
                        ("empty-with-shm", "-shm", shm_bytes),
                        ("empty-with-28-zero-journal", "-journal", (b"\x00" * 28) + b"unrelated"),
                        ("empty-with-nonzero-init-journal", "-journal", bytes(nonzero_init_j)),
                    ):
                        bad_db = ws / f"bad-{bad_label}.db"
                        bad_db.write_bytes(b"")
                        bad_sidecar = bad_db.with_name(bad_db.name + suffix)
                        bad_sidecar.write_bytes(payload)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.ensure_store_delete_for_nfs(bad_db)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bad_sidecar.read_bytes(), payload)

                # 6. Lazy & bounded WAL scan + no hardcoded 30s timeout:
                #    - _parse_wal_frame_pgnos is NOT called when -shm is absent, complete, or short prefix.
                #    - When -shm is an interrupted frame map referencing only K frames, max_frames=K is passed.
                with self.subTest(case="lazy-bounded-wal-scan-and-no-fixed-timeout"):
                    for label, shm_payload in (
                        ("no-shm", None),
                        ("complete-shm", shm_bytes),
                        ("version-prefix-shm", struct.pack("=I", 3007000)[:3]),
                    ):
                        db = ws / f"lazy-{label}.db"
                        db.write_bytes(db_bytes)
                        wal = db.with_name(db.name + "-wal")
                        wal.write_bytes(wal_bytes)
                        payload = {
                            "db_path": str(db),
                            "db_dev": os.lstat(db).st_dev,
                            "db_ino": os.lstat(db).st_ino,
                            "wal": {"path": str(wal), "dev": os.lstat(wal).st_dev, "ino": os.lstat(wal).st_ino},
                        }
                        if shm_payload is not None:
                            shm = db.with_name(db.name + "-shm")
                            shm.write_bytes(shm_payload)
                            payload["shm"] = {"path": str(shm), "dev": os.lstat(shm).st_dev, "ino": os.lstat(shm).st_ino}
                        with mock.patch.object(
                            self.helper,
                            "_parse_wal_frame_pgnos",
                            side_effect=AssertionError(f"unexpected full WAL scan for {label}"),
                        ):
                            res = self.helper._inspect_sidecars_direct(payload)
                        self.assertTrue(res["ok"], label)

                    # Frame-map referencing only first 2 frames passes max_frames=2 to _parse_wal_frame_pgnos.
                    two_frame_shm = bytearray(32768)
                    two_frame_shm[136:144] = shm_bytes[136:144]  # first 2 aPgno u32 entries only
                    db2 = ws / "lazy-bounded-2.db"
                    db2.write_bytes(db_bytes)
                    wal2 = db2.with_name(db2.name + "-wal")
                    wal2.write_bytes(wal_bytes)
                    shm2 = db2.with_name(db2.name + "-shm")
                    shm2.write_bytes(bytes(two_frame_shm))
                    payload2 = {
                        "db_path": str(db2),
                        "db_dev": os.lstat(db2).st_dev,
                        "db_ino": os.lstat(db2).st_ino,
                        "wal": {"path": str(wal2), "dev": os.lstat(wal2).st_dev, "ino": os.lstat(wal2).st_ino},
                        "shm": {"path": str(shm2), "dev": os.lstat(shm2).st_dev, "ino": os.lstat(shm2).st_ino},
                    }
                    seen_limits = []
                    real_parse = self.helper._parse_wal_frame_pgnos

                    def spy_parse(*args, **kwargs):
                        seen_limits.append(kwargs.get("max_frames"))
                        return real_parse(*args, **kwargs)

                    with mock.patch.object(self.helper, "_parse_wal_frame_pgnos", side_effect=spy_parse):
                        res2 = self.helper._inspect_sidecars_direct(payload2)
                    self.assertTrue(res2["ok"])
                    self.assertTrue(res2["shm_is_interrupted"])
                    self.assertEqual(seen_limits, [2])

                    # Verify subprocess helper does not impose a 30s cutoff.
                    real_run = subprocess.run
                    seen_timeouts = []

                    def spy_run(*args, **kwargs):
                        seen_timeouts.append(kwargs.get("timeout"))
                        return real_run(*args, **kwargs)

                    with mock.patch.object(self.helper.subprocess, "run", side_effect=spy_run):
                        self.assertTrue(self.helper.is_wal_store_for_nfs(db2))
                    self.assertEqual(seen_timeouts, [None])

                # 7. Neither retained WAL conversion without -shm nor cached-board probe (is_wal_store_for_nfs)
                #    requires working WAL shared memory (-shm):
                #    - is_wal_store_for_nfs never opens SQLite (even with complete -shm or no -shm).
                #    - ensure_store_delete_for_nfs on WAL without -shm enters locking_mode=EXCLUSIVE first.
                with self.subTest(case="shm-free-probe-and-noshm-wal-conversion"):
                    wal_complete = ws / "probe-complete-shm.db"
                    wal_complete.write_bytes(db_bytes)
                    wal_complete.with_name(wal_complete.name + "-wal").write_bytes(wal_bytes)
                    wal_complete.with_name(wal_complete.name + "-shm").write_bytes(shm_bytes)

                    wal_noshm = ws / "convert-noshm.db"
                    _seed_wal_db(wal_noshm, "noshm-retained")
                    self.assertFalse(wal_noshm.with_name(wal_noshm.name + "-shm").exists())

                    with mock.patch.object(
                        self.helper.sqlite3,
                        "connect",
                        side_effect=AssertionError("is_wal_store_for_nfs must not open sqlite/-shm"),
                    ):
                        self.assertTrue(self.helper.is_wal_store_for_nfs(wal_complete))
                        self.assertTrue(self.helper.is_wal_store_for_nfs(wal_noshm))

                    # Converting wal_noshm enters PRAGMA locking_mode=EXCLUSIVE before PRAGMA journal_mode
                    # and never creates a -shm file.
                    real_connect = self.helper._connect_live_sqlite
                    executed_sql = []

                    class _SpyConn:
                        def __init__(self, inner):
                            self._inner = inner

                        def execute(self, sql, *args, **kwargs):
                            executed_sql.append(sql)
                            return self._inner.execute(sql, *args, **kwargs)

                        def __getattr__(self, name):
                            return getattr(self._inner, name)

                    def spy_connect(target, *, tracking_path, **kwargs):
                        conn = real_connect(target, tracking_path=tracking_path, **kwargs)
                        if "?mode=rw" in str(target):
                            return _SpyConn(conn)
                        return conn

                    with mock.patch.object(self.helper, "_connect_live_sqlite", side_effect=spy_connect):
                        self.assertTrue(self.helper.ensure_store_delete_for_nfs(wal_noshm))
                    self.assertIn("PRAGMA locking_mode=EXCLUSIVE", executed_sql)
                    self.assertLess(
                        executed_sql.index("PRAGMA locking_mode=EXCLUSIVE"),
                        executed_sql.index("PRAGMA journal_mode"),
                    )
                    _assert_delete_on_disk(self, wal_noshm)

    def test_failed_shm_unlink_retains_wal_empty_journal_pair_and_presync_interrupted_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            # Seed crashed multi-frame WAL + populated frame-map -shm (zeroed WalIndexHdr).
            src = root / "src-wal-retain.db"
            c_src = sqlite3.connect(str(src), isolation_level=None)
            try:
                c_src.execute("PRAGMA journal_mode=WAL")
                c_src.execute("PRAGMA wal_autocheckpoint=0")
                c_src.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
                for i in range(10):
                    c_src.execute("INSERT INTO items VALUES (?, ?)", (i, f"keep-{i}-" + ("w" * 1500)))
                db_bytes = src.read_bytes()
                wal_bytes = src.with_name(src.name + "-wal").read_bytes()
                shm_bytes = src.with_name(src.name + "-shm").read_bytes()
            finally:
                c_src.close()
            fmap_shm = (b"\x00" * 96) + shm_bytes[96:]

            with mock.patch.dict(os.environ, env):
                # 1. If -shm unlink fails (read-only directory permissions), BOTH startup and on-demand
                #    conversion must NOT open/close a writable SQLite WAL connection that would checkpoint
                #    and remove -wal; -wal frames remain intact so retry after fix recovers cleanly.
                if os.geteuid() != 0:
                    for path_name, convert_fn in (
                        ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(p.parent, p)),
                        ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                    ):
                        with self.subTest(case=f"failed-shm-unlink-retains-wal-{path_name}"):
                            sub = ws / f"ro-unlink-{path_name}"
                            sub.mkdir()
                            db = sub / "store.db"
                            wal = sub / "store.db-wal"
                            shm = sub / "store.db-shm"
                            db.write_bytes(db_bytes)
                            wal.write_bytes(wal_bytes)
                            shm.write_bytes(fmap_shm)
                            sub.chmod(0o555)
                            try:
                                with self.assertRaises(self.helper.RetainedWALError):
                                    convert_fn(db)
                                # Crucial invariant: -wal was NOT checkpointed/deleted when unlink failed!
                                self.assertTrue(wal.exists())
                                self.assertEqual(wal.read_bytes(), wal_bytes)
                                self.assertTrue(shm.exists())
                                self.assertEqual(shm.read_bytes(), fmap_shm)
                            finally:
                                sub.chmod(0o755)
                            # Retry once directory is writable recovers all 10 rows to DELETE cleanly.
                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            chk = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 10)
                            finally:
                                chk.close()

                # Also test root-independent failed -shm unlink via a live WAL reader in another process:
                # -wal frames must remain untouched while blocked, then recover once the reader exits.
                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(p.parent, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    with self.subTest(case=f"blocked-shm-unlink-retains-wal-{path_name}"):
                        db = ws / f"reader-block-{path_name}.db"
                        wal = db.with_name(db.name + "-wal")
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(db_bytes)
                        wal.write_bytes(wal_bytes)
                        shm.write_bytes(fmap_shm)
                        # Hold a shared fcntl lock on -shm from another process (simulating an active reader
                        # blocking -shm unlink without opening SQLite on the interrupted header).
                        holder = subprocess.Popen(
                            [
                                sys.executable,
                                "-c",
                                "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDONLY); "
                                "fcntl.lockf(fd, fcntl.LOCK_SH); print('LOCKED', flush=True); sys.stdin.read()",
                                os.fspath(shm),
                            ],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            text=True,
                        )
                        try:
                            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "in use by an active reader"):
                                convert_fn(db)
                            # -wal frames and -shm stay completely untouched when unlink fails.
                            self.assertTrue(wal.exists())
                            self.assertEqual(wal.read_bytes(), wal_bytes)
                            self.assertTrue(shm.exists())
                            self.assertEqual(shm.read_bytes(), fmap_shm)
                        finally:
                            holder.stdin.close()
                            holder.stdout.close()
                            holder.wait(timeout=10)
                        convert_fn(db)
                        _assert_delete_on_disk(self, db)
                        chk = sqlite3.connect(str(db))
                        try:
                            self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 10)
                        finally:
                            chk.close()

                # 2. Empty 0-byte primary + empty 0-byte -journal pair is accepted on check_only,
                #    startup reconcile, staged profile import, and live on-demand open, while
                #    non-empty invalid companions and empty -wal/-shm still fail closed.
                with self.subTest(case="empty-primary-with-empty-journal-pair"):
                    for label in ("check-only", "startup", "live"):
                        edb = ws / f"empty-pair-{label}.db"
                        ej = edb.with_name(edb.name + "-journal")
                        edb.write_bytes(b"")
                        ej.write_bytes(b"")
                        if label == "check-only":
                            self.assertEqual(self.helper.reconcile_databases(ws, [edb], check_only=True), [])
                        elif label == "startup":
                            self.assertEqual(self.helper.reconcile_databases(ws, [edb], check_only=False), [])
                        else:
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(edb))
                        # Subsequent normal SQLite write works cleanly in DELETE mode.
                        wc = sqlite3.connect(str(edb), isolation_level=None)
                        try:
                            wc.execute("PRAGMA journal_mode=DELETE")
                            wc.execute("CREATE TABLE t (x INT)")
                            wc.execute("INSERT INTO t VALUES (42)")
                        finally:
                            wc.close()
                        _assert_delete_on_disk(self, edb)

                    staged = root / "staged-empty-pair"
                    staged.mkdir()
                    (staged / "state.db").write_bytes(b"")
                    (staged / "state.db-journal").write_bytes(b"")
                    self.assertEqual(self.helper.prepare_imported_profile_for_nfs(staged), [])

                    # Non-empty invalid companion or empty -wal/-shm beside 0-byte primary still fails closed.
                    for bad_label, suffix, payload in (
                        ("1b-journal", "-journal", b"x"),
                        ("16z-journal", "-journal", b"\x00" * 16),
                        ("28z-journal", "-journal", (b"\x00" * 28) + b"notes"),
                        ("empty-wal", "-wal", b""),
                        ("empty-shm", "-shm", b""),
                    ):
                        bad_e = ws / f"bad-empty-{bad_label}.db"
                        bad_c = bad_e.with_name(bad_e.name + suffix)
                        bad_e.write_bytes(b"")
                        bad_c.write_bytes(payload)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.reconcile_databases(ws, [bad_e], check_only=False)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bad_c.read_bytes(), payload)

                # 3. Populated DELETE-mode DB with interrupted pre-sync zero-magic -journal
                #    recovers on check_only, startup reconcile, and live open while preserving
                #    committed rows and rejecting forged/unrelated files untouched.
                with self.subTest(case="populated-delete-presync-interrupted-journal"):
                    pop_seed = root / "pop-presync-seed.db"
                    cp = sqlite3.connect(str(pop_seed), isolation_level=None)
                    try:
                        cp.execute("PRAGMA journal_mode=DELETE")
                        cp.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
                        for i in range(4):
                            cp.execute("INSERT INTO t VALUES (?, ?)", (i, f"committed-{i}-" + ("p" * 900)))
                    finally:
                        cp.close()
                    pop_db_bytes = pop_seed.read_bytes()

                    # Capture genuine active pre-sync zero-magic journal from SQLite.
                    cp2 = sqlite3.connect(str(pop_seed), isolation_level=None)
                    try:
                        cp2.execute("BEGIN EXCLUSIVE")
                        cp2.execute("UPDATE t SET body = 'uncommitted' WHERE id = 1")
                        full_presync = pop_seed.with_name(pop_seed.name + "-journal").read_bytes()
                        cp2.execute("ROLLBACK")
                    finally:
                        cp2.close()
                    self.assertEqual(full_presync[:8], b"\x00" * 8)
                    sector_size = struct.unpack_from(">I", full_presync, 20)[0]
                    page_size = struct.unpack_from(">I", full_presync, 24)[0]

                    valid_truncations = (
                        ("mid-pgno-2b", full_presync[: sector_size + 2]),
                        ("pgno-only-4b", full_presync[: sector_size + 4]),
                        ("pgno-plus-partial-page", full_presync[: sector_size + 4 + 128]),
                        ("full-page-plus-partial-cksum", full_presync[: sector_size + 4 + page_size + 2]),
                    )
                    for label, trunc_j in valid_truncations:
                        for mode in ("check-only", "startup", "live"):
                            tdb = ws / f"presync-{label}-{mode}.db"
                            tj = tdb.with_name(tdb.name + "-journal")
                            tdb.write_bytes(pop_db_bytes)
                            tj.write_bytes(trunc_j)
                            if mode == "check-only":
                                self.assertEqual(self.helper.reconcile_databases(ws, [tdb], check_only=True), [])
                            elif mode == "startup":
                                self.assertEqual(self.helper.reconcile_databases(ws, [tdb], check_only=False), [])
                            else:
                                self.assertFalse(self.helper.ensure_store_delete_for_nfs(tdb))
                            # Committed rows survive and a subsequent write cleans up the pre-sync journal.
                            vc = sqlite3.connect(str(tdb), isolation_level=None)
                            try:
                                self.assertEqual(vc.execute("SELECT COUNT(*) FROM t").fetchone()[0], 4)
                                vc.execute("INSERT INTO t VALUES (99, 'post-recovery')")
                                self.assertEqual(vc.execute("SELECT COUNT(*) FROM t").fetchone()[0], 5)
                            finally:
                                vc.close()
                            _assert_delete_on_disk(self, tdb)

                    # Negative/forged pre-sync cases must fail closed untouched with preservation advice.
                    bad_page_bytes = bytearray(full_presync[: sector_size + 4 + 64])
                    bad_page_bytes[sector_size + 4] ^= 0xFF
                    bad_pgno = bytearray(full_presync[: sector_size + 4])
                    struct.pack_into(">I", bad_pgno, sector_size, 9999)
                    bad_init_size = bytearray(full_presync[: sector_size + 4])
                    struct.pack_into(">I", bad_init_size, 16, 999)
                    bad_synced_cksum = bytearray(self.helper._ROLLBACK_JOURNAL_MAGIC + full_presync[8 : sector_size + 4 + page_size + 2])
                    bad_synced_cksum[-1] ^= 0xFF
                    bad_npage = bytearray(full_presync[: sector_size + 4])
                    struct.pack_into(">I", bad_npage, 8, 1)

                    for bad_label, bad_j in (
                        ("mismatched-page-bytes", bytes(bad_page_bytes)),
                        ("out-of-range-pgno", bytes(bad_pgno)),
                        ("mismatched-init-db-size", bytes(bad_init_size)),
                        ("mismatched-synced-partial-cksum", bytes(bad_synced_cksum)),
                        ("nonzero-npage-presync", bytes(bad_npage)),
                    ):
                        bdb = ws / f"bad-presync-{bad_label}.db"
                        bj = bdb.with_name(bdb.name + "-journal")
                        bdb.write_bytes(pop_db_bytes)
                        bj.write_bytes(bad_j)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.ensure_store_delete_for_nfs(bdb)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bj.read_bytes(), bad_j)

    def test_readonly_wal_retains_shm_delete_shm_pin_mode_race_and_truncated_zero_init_header(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            # Seed WAL DB + multi-frame -wal + complete and frame-map -shm snapshots.
            src = root / "src-ro-wal.db"
            c_src = sqlite3.connect(str(src), isolation_level=None)
            try:
                c_src.execute("PRAGMA journal_mode=WAL")
                c_src.execute("PRAGMA wal_autocheckpoint=0")
                c_src.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
                for i in range(6):
                    c_src.execute("INSERT INTO items VALUES (?, ?)", (i, f"row-{i}-" + ("v" * 1200)))
                wal_db_bytes = src.read_bytes()
                wal_bytes = src.with_name(src.name + "-wal").read_bytes()
                complete_shm_bytes = src.with_name(src.name + "-shm").read_bytes()
            finally:
                c_src.close()
            fmap_shm_bytes = (b"\x00" * 96) + complete_shm_bytes[96:]

            # Seed a second distinct complete -shm with different content/hash for TOCTOU swap tests.
            src2 = root / "src-ro-wal-alt.db"
            c_src2 = sqlite3.connect(str(src2), isolation_level=None)
            try:
                c_src2.execute("PRAGMA journal_mode=WAL")
                c_src2.execute("PRAGMA wal_autocheckpoint=0")
                c_src2.execute("CREATE TABLE other (k INTEGER PRIMARY KEY, v TEXT)")
                c_src2.execute("INSERT INTO other VALUES (1, 'different-shm-hash')")
                alt_shm_bytes = src2.with_name(src2.name + "-shm").read_bytes()
            finally:
                c_src2.close()
            self.assertNotEqual(alt_shm_bytes, complete_shm_bytes)

            # Seed clean DELETE DB bytes for mode-race / stale-shm-pin tests.
            del_src = root / "src-delete.db"
            c_del = sqlite3.connect(str(del_src), isolation_level=None)
            try:
                c_del.execute("PRAGMA journal_mode=DELETE")
                c_del.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT)")
                c_del.execute("INSERT INTO items VALUES (1, 'delete-row')")
            finally:
                c_del.close()
            del_db_bytes = del_src.read_bytes()

            with mock.patch.dict(os.environ, env):
                # 1. Read-only (non-root) or locked (root-independent) -wal must abort BEFORE
                #    unlinking -shm, leaving BOTH -shm and -wal completely untouched on disk.
                if os.geteuid() != 0:
                    for path_name, convert_fn in (
                        ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(p.parent, p)),
                        ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                    ):
                        with self.subTest(case=f"readonly-wal-retains-shm-{path_name}"):
                            db = ws / f"ro-wal-{path_name}.db"
                            wal = db.with_name(db.name + "-wal")
                            shm = db.with_name(db.name + "-shm")
                            db.write_bytes(wal_db_bytes)
                            wal.write_bytes(wal_bytes)
                            shm.write_bytes(fmap_shm_bytes)
                            wal.chmod(0o444)
                            try:
                                with self.assertRaisesRegex(self.helper.RetainedWALError, "writable"):
                                    convert_fn(db)
                                self.assertTrue(shm.exists())
                                self.assertEqual(shm.read_bytes(), fmap_shm_bytes)
                                self.assertTrue(wal.exists())
                                self.assertEqual(wal.read_bytes(), wal_bytes)
                            finally:
                                wal.chmod(0o644)
                            convert_fn(db)
                            _assert_delete_on_disk(self, db)
                            chk = sqlite3.connect(str(db))
                            try:
                                self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 6)
                            finally:
                                chk.close()

                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(p.parent, p)),
                    ("live", lambda p: self.assertTrue(self.helper.ensure_store_delete_for_nfs(p))),
                ):
                    with self.subTest(case=f"locked-wal-retains-shm-{path_name}"):
                        db = ws / f"locked-wal-{path_name}.db"
                        wal = db.with_name(db.name + "-wal")
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(wal_db_bytes)
                        wal.write_bytes(wal_bytes)
                        shm.write_bytes(fmap_shm_bytes)
                        holder = subprocess.Popen(
                            [
                                sys.executable,
                                "-c",
                                "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDONLY); "
                                "fcntl.lockf(fd, fcntl.LOCK_SH); print('LOCKED', flush=True); sys.stdin.read()",
                                os.fspath(wal),
                            ],
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            text=True,
                        )
                        try:
                            self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "locked by another process"):
                                convert_fn(db)
                            self.assertTrue(shm.exists())
                            self.assertEqual(shm.read_bytes(), fmap_shm_bytes)
                            self.assertTrue(wal.exists())
                            self.assertEqual(wal.read_bytes(), wal_bytes)
                        finally:
                            holder.stdin.close()
                            holder.stdout.close()
                            holder.wait(timeout=10)
                        convert_fn(db)
                        _assert_delete_on_disk(self, db)
                        chk = sqlite3.connect(str(db))
                        try:
                            self.assertEqual(chk.execute("SELECT COUNT(*) FROM items").fetchone()[0], 6)
                        finally:
                            chk.close()

                # 2. DELETE-path shm_pin TOCTOU + concurrent mode-flip races + WAL -shm reappearance
                #    must all fail closed with preservation-first guidance on BOTH quiescent and live paths.
                real_connect = self.helper._connect_live_sqlite

                for path_name, convert_fn in (
                    ("quiescent", lambda p: self.helper.convert_wal_database_to_delete(p.parent, p)),
                    ("live", lambda p: self.helper.ensure_store_delete_for_nfs(p)),
                ):
                    with self.subTest(case=f"delete-shm-swapped-after-inspect-{path_name}"):
                        db = ws / f"del-shm-swap-{path_name}.db"
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(del_db_bytes)
                        shm.write_bytes(complete_shm_bytes)
                        swapped = {"done": False}

                        def swap_before_connect(target, *, tracking_path, **kwargs):
                            if not swapped["done"]:
                                swapped["done"] = True
                                shm.write_bytes(alt_shm_bytes)
                            return real_connect(target, tracking_path=tracking_path, **kwargs)

                        with mock.patch.object(self.helper, "_connect_live_sqlite", side_effect=swap_before_connect):
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "changed during inspection") as ctx:
                                convert_fn(db)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertTrue(shm.exists())
                        self.assertEqual(shm.read_bytes(), alt_shm_bytes)

                    with self.subTest(case=f"delete-flipped-to-wal-race-{path_name}"):
                        db = ws / f"del-to-wal-race-{path_name}.db"
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(del_db_bytes)
                        shm.write_bytes(complete_shm_bytes)
                        flipped = {"done": False}

                        def flip_to_wal_before_connect(target, *, tracking_path, **kwargs):
                            if not flipped["done"]:
                                flipped["done"] = True
                                db.write_bytes(wal_db_bytes)
                                db.with_name(db.name + "-wal").write_bytes(wal_bytes)
                            return real_connect(target, tracking_path=tracking_path, **kwargs)

                        with mock.patch.object(self.helper, "_connect_live_sqlite", side_effect=flip_to_wal_before_connect):
                            with self.assertRaisesRegex(
                                self.helper.RetainedWALError, "journal_mode changed during inspection"
                            ) as ctx:
                                convert_fn(db)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertTrue(db.with_name(db.name + "-wal").exists())
                        self.assertEqual(db.with_name(db.name + "-wal").read_bytes(), wal_bytes)
                        self.assertTrue(shm.exists())

                    with self.subTest(case=f"wal-flipped-to-delete-race-{path_name}"):
                        db = ws / f"wal-to-del-race-{path_name}.db"
                        wal = db.with_name(db.name + "-wal")
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(wal_db_bytes)
                        wal.write_bytes(wal_bytes)
                        shm.write_bytes(complete_shm_bytes)
                        flipped = {"done": False}

                        def flip_to_del_before_connect(target, *, tracking_path, **kwargs):
                            if not flipped["done"]:
                                flipped["done"] = True
                                wal.unlink()
                                db.write_bytes(del_db_bytes)
                            return real_connect(target, tracking_path=tracking_path, **kwargs)

                        with mock.patch.object(self.helper, "_connect_live_sqlite", side_effect=flip_to_del_before_connect):
                            with self.assertRaisesRegex(
                                self.helper.RetainedWALError, "journal_mode changed during inspection"
                            ) as ctx:
                                convert_fn(db)
                        assert_ambiguous_guidance(ctx.exception)

                    with self.subTest(case=f"wal-shm-reappeared-before-exclusive-{path_name}"):
                        db = ws / f"wal-shm-reappear-{path_name}.db"
                        wal = db.with_name(db.name + "-wal")
                        shm = db.with_name(db.name + "-shm")
                        db.write_bytes(wal_db_bytes)
                        wal.write_bytes(wal_bytes)
                        shm.write_bytes(complete_shm_bytes)
                        reappeared = {"done": False}

                        def recreate_shm_before_connect(target, *, tracking_path, **kwargs):
                            if not reappeared["done"]:
                                reappeared["done"] = True
                                shm.write_bytes(alt_shm_bytes)
                            return real_connect(target, tracking_path=tracking_path, **kwargs)

                        with mock.patch.object(self.helper, "_connect_live_sqlite", side_effect=recreate_shm_before_connect):
                            with self.assertRaisesRegex(self.helper.RetainedWALError, "appeared during inspection") as ctx:
                                convert_fn(db)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertTrue(wal.exists())
                        self.assertEqual(wal.read_bytes(), wal_bytes)
                        self.assertTrue(shm.exists())
                        self.assertEqual(shm.read_bytes(), alt_shm_bytes)

                with self.subTest(case="unpinned-shm-refused-by-exclusive-unlink"):
                    db = ws / "unpinned-shm.db"
                    shm = db.with_name(db.name + "-shm")
                    db.write_bytes(del_db_bytes)
                    shm.write_bytes(complete_shm_bytes)
                    conn = sqlite3.connect(str(db), isolation_level=None)
                    try:
                        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                        conn.execute("BEGIN EXCLUSIVE")
                        conn.execute("COMMIT")
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "appeared during inspection") as ctx:
                            self.helper._unlink_stale_shm_under_exclusive_lock(ws, db, conn, shm_pin=None)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertTrue(shm.exists())
                    finally:
                        conn.close()

                # 3. init_db_size=0 rollback journal with a truncated 2nd chained header sector
                #    recovers on check_only, startup reconcile, and live open while rejecting
                #    invalid/mismatched trailing bytes and pre-sync init_db_size=0 on populated DBs.
                with self.subTest(case="zero-init-truncated-second-header"):
                    sector_size = 512
                    page_size = 4096
                    magic = self.helper._ROLLBACK_JOURNAL_MAGIC
                    hdr1 = magic + struct.pack(">IIIII", 0, 0x11223344, 0, sector_size, page_size)
                    sector1 = hdr1 + (b"\x00" * (sector_size - len(hdr1)))
                    hdr2_synced = magic + struct.pack(">IIIII", 0, 0x55667788, 0, sector_size, page_size)
                    hdr2_eof_npage = magic + struct.pack(">IIIII", 0xFFFFFFFF, 0x55667788, 0, sector_size, page_size)
                    hdr2_presync = (b"\x00" * 8) + struct.pack(">IIIII", 0, 0x99AABBCC, 0, sector_size, page_size)

                    valid_second_prefixes = (
                        ("magic-4b", hdr2_synced[:4]),
                        ("presync-zero-8b", hdr2_presync[:8]),
                        ("magic-npage0-12b", hdr2_synced[:12]),
                        ("magic-npage-eof-12b", hdr2_eof_npage[:12]),
                        ("init0-20b", hdr2_synced[:20]),
                        ("sector-partial-page-26b", hdr2_synced[:26]),
                    )
                    for label, prefix in valid_second_prefixes:
                        for mode in ("check-only", "startup", "live"):
                            edb = ws / f"zinit-{label}-{mode}.db"
                            ej = edb.with_name(edb.name + "-journal")
                            edb.write_bytes(b"")
                            ej.write_bytes(sector1 + prefix)
                            if mode == "check-only":
                                self.assertEqual(self.helper.reconcile_databases(ws, [edb], check_only=True), [])
                            elif mode == "startup":
                                self.assertEqual(self.helper.reconcile_databases(ws, [edb], check_only=False), [])
                            else:
                                self.assertFalse(self.helper.ensure_store_delete_for_nfs(edb))
                            wc = sqlite3.connect(str(edb), isolation_level=None)
                            try:
                                wc.execute("PRAGMA journal_mode=DELETE")
                                wc.execute("CREATE TABLE ok (x INT)")
                                wc.execute("INSERT INTO ok VALUES (7)")
                            finally:
                                wc.close()
                            _assert_delete_on_disk(self, edb)

                    bad_second_prefixes = (
                        ("arbitrary-text", b"notes"),
                        ("bad-npage-1", magic + struct.pack(">I", 1)),
                        ("nonzero-init-db-size", magic + struct.pack(">III", 0, 0x1234, 1)),
                        ("wrong-sector-size", magic + struct.pack(">IIII", 0, 0x1234, 0, 1024)),
                        ("wrong-page-size", (magic + struct.pack(">IIIII", 0, 0x1234, 0, sector_size, 8192))[:27]),
                    )
                    for bad_label, bad_prefix in bad_second_prefixes:
                        bdb = ws / f"bad-zinit-{bad_label}.db"
                        bj = bdb.with_name(bdb.name + "-journal")
                        bdb.write_bytes(b"")
                        payload = sector1 + bad_prefix
                        bj.write_bytes(payload)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.reconcile_databases(ws, [bdb], check_only=False)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bj.read_bytes(), payload)

                    # Pre-sync zero-magic init_db_size=0 journal (> 1 sector) beside a populated DB
                    # must fail closed untouched.
                    presync_hdr1 = (b"\x00" * 8) + struct.pack(">IIIII", 0, 0x11223344, 0, sector_size, page_size)
                    presync_sector1 = presync_hdr1 + (b"\x00" * (sector_size - len(presync_hdr1)))
                    pdb = ws / "bad-presync-zinit-populated.db"
                    pj = pdb.with_name(pdb.name + "-journal")
                    pdb.write_bytes(del_db_bytes)
                    bad_pop_payload = presync_sector1 + hdr2_presync[:12]
                    pj.write_bytes(bad_pop_payload)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.ensure_store_delete_for_nfs(pdb)
                    assert_ambiguous_guidance(ctx.exception)
                    self.assertEqual(pj.read_bytes(), bad_pop_payload)

    def test_reused_presync_journal_tail_and_spilled_initial_primary_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            ws = home_dir / "workspace"
            ws.mkdir(parents=True)

            def assert_ambiguous_guidance(exc: BaseException) -> None:
                msg = str(exc)
                self.assertIn("preserve", msg)
                self.assertIn("establish which store owns each file before opening any of them writable", msg)
                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                self.assertNotIn("journal_mode=DELETE", msg)

            with mock.patch.dict(os.environ, env):
                # 1. Reused cold pre-sync rollback journal on populated projects.db with full-length tail:
                #    Update 1 wrote record 1 before sync and stopped; Update 2 reused the file without
                #    truncation, wrote a new pre-sync header with nonce2, and stopped before replacing
                #    the 4-byte checksum. All retry stop points recover cleanly while tampered/unrelated
                #    files stay rejected untouched.
                with self.subTest(case="reused-presync-journal-full-length-tail"):
                    seed = root / "projects-seed.db"
                    cs = sqlite3.connect(str(seed), isolation_level=None)
                    try:
                        cs.execute("PRAGMA journal_mode=DELETE")
                        cs.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, payload TEXT)")
                        for i in range(1, 20):
                            cs.execute("INSERT INTO projects VALUES (?, ?, ?)", (i, f"proj-{i}", f"data-{i}-" + ("p" * 600)))
                    finally:
                        cs.close()
                    orig_db = seed.read_bytes()

                    # Capture real pre-sync record-1 journal from Update 1.
                    c1 = sqlite3.connect(str(seed), isolation_level=None)
                    try:
                        c1.execute("BEGIN EXCLUSIVE")
                        c1.execute("UPDATE projects SET name = 'update-1' WHERE id = 1")
                        j1 = seed.with_name(seed.name + "-journal").read_bytes()
                        c1.execute("ROLLBACK")
                    finally:
                        c1.close()
                    self.assertEqual(j1[:8], b"\x00" * 8)
                    nonce1 = struct.unpack_from(">I", j1, 12)[0]
                    init_db_size = struct.unpack_from(">I", j1, 16)[0]
                    sector_size = struct.unpack_from(">I", j1, 20)[0]
                    page_size = struct.unpack_from(">I", j1, 24)[0]
                    record_size = 4 + page_size + 4
                    self.assertGreaterEqual(len(j1), sector_size + record_size)
                    self.assertEqual(len(orig_db), init_db_size * page_size)
                    self.assertGreaterEqual(init_db_size, 3)

                    pgno1 = struct.unpack_from(">I", j1, sector_size)[0]
                    alt_pgno = 1 if pgno1 != 1 else 2
                    third_pgno = next(p for p in range(1, init_db_size + 1) if p not in (pgno1, alt_pgno))
                    alt_page = orig_db[(alt_pgno - 1) * page_size : alt_pgno * page_size]
                    pg1_page = orig_db[(pgno1 - 1) * page_size : pgno1 * page_size]
                    third_page = orig_db[(third_pgno - 1) * page_size : third_pgno * page_size]
                    self.assertNotEqual(alt_page, pg1_page)
                    self.assertNotEqual(third_page, alt_page)
                    self.assertNotEqual(third_page, pg1_page)

                    # Build Update 2's reused header with a distinct nonce2 and stale full-length tail.
                    nonce2 = (nonce1 ^ 0x5A5A5A5A) & 0xFFFFFFFF
                    nonce3 = (nonce1 ^ 0xA5A5A5A5) & 0xFFFFFFFF
                    self.assertNotEqual(nonce2, nonce1)
                    j_after_nonce2 = bytearray(j1[: sector_size + record_size])
                    struct.pack_into(">I", j_after_nonce2, 12, nonce2)
                    # Confirm stale checksum genuinely mismatches nonce2 before testing recovery.
                    stale_cksum = struct.unpack_from(">I", j_after_nonce2, sector_size + 4 + page_size)[0]
                    expected_cksum2 = self.helper._rollback_journal_page_cksum(pg1_page, nonce2)
                    self.assertNotEqual(stale_cksum, expected_cksum2)

                    # Stop point (b): Update 2 wrote alt_pgno (4B), stopped before overwriting page bytes.
                    j_after_alt_pgno = bytearray(j_after_nonce2)
                    struct.pack_into(">I", j_after_alt_pgno, sector_size, alt_pgno)

                    # Stop point (c): Update 2 wrote alt_pgno + 128 bytes of alt_page over pg1_page.
                    j_mid_alt_page = bytearray(j_after_alt_pgno)
                    j_mid_alt_page[sector_size + 4 : sector_size + 4 + 128] = alt_page[:128]

                    # Stop point (d): Update 2 wrote alt_pgno + full alt_page, stopped before replacing checksum.
                    j_full_alt_page = bytearray(j_after_alt_pgno)
                    j_full_alt_page[sector_size + 4 : sector_size + 4 + page_size] = alt_page

                    # Stop point (e): Update 2 replaced only first 2 bytes of the 4-byte checksum.
                    j_partial_cksum = bytearray(j_full_alt_page)
                    ck2_bytes = struct.pack(">I", self.helper._rollback_journal_page_cksum(alt_page, nonce2))
                    j_partial_cksum[sector_size + 4 + page_size : sector_size + 4 + page_size + 2] = ck2_bytes[:2]

                    # Stop point (f): Short-EOF cold journal (Update 1 stopped 2B into checksum,
                    # Update 2 wrote nonce2 and stopped before overwriting those 2 checksum bytes).
                    j_short_mid_cksum = bytearray(j1[: sector_size + 4 + page_size + 2])
                    struct.pack_into(">I", j_short_mid_cksum, 12, nonce2)

                    # Stop point (g): Short-EOF cold journal (Update 1 stopped 200B into page[pgno1],
                    # Update 2 wrote nonce2 + alt_pgno and stopped before overwriting page bytes).
                    j_short_alt_pgno = bytearray(j1[: sector_size + 4 + 200])
                    struct.pack_into(">I", j_short_alt_pgno, 12, nonce2)
                    struct.pack_into(">I", j_short_alt_pgno, sector_size, alt_pgno)

                    # Stop point (h): Short-EOF < 16B (Update 1 wrote 8B of pg1_page, Update 2
                    # wrote nonce2 + alt_pgno and stopped before writing any bytes of alt_page).
                    j_short_8b_alt_pgno = bytearray(j1[: sector_size + 4 + 8])
                    struct.pack_into(">I", j_short_8b_alt_pgno, 12, nonce2)
                    struct.pack_into(">I", j_short_8b_alt_pgno, sector_size, alt_pgno)

                    # Stop point (i): Short-EOF 8B split across alt_page[:3] + pg1_page[3:8].
                    j_short_8b_split = bytearray(j_short_8b_alt_pgno)
                    j_short_8b_split[sector_size + 4 : sector_size + 4 + 3] = alt_page[:3]

                    # Stop point (j): Full record retaining fewer than 16 differing bytes at the end.
                    last_diff_idx = max(i for i in range(page_size) if alt_page[i] != pg1_page[i])
                    split_near_end = max(1, last_diff_idx - 5)
                    self.assertLess(page_size - split_near_end, 16)
                    self.assertNotEqual(alt_page[split_near_end:], pg1_page[split_near_end:])
                    j_tail_lt16 = bytearray(j_after_alt_pgno)
                    j_tail_lt16[sector_size + 4 : sector_size + 4 + split_near_end] = alt_page[:split_near_end]

                    # Stop point (k): 3rd attempt mixing 3 pages (third_page[:400] + alt_page[400:1500] + pg1_page[1500:]).
                    j_third_3pages = bytearray(j_after_nonce2)
                    struct.pack_into(">I", j_third_3pages, 12, nonce3)
                    struct.pack_into(">I", j_third_3pages, sector_size, third_pgno)
                    j_third_3pages[sector_size + 4 : sector_size + 4 + 400] = third_page[:400]
                    j_third_3pages[sector_size + 4 + 400 : sector_size + 4 + 1500] = alt_page[400:1500]

                    # Stop point (l): 3rd attempt stopped after writing third_pgno (0B of third_page),
                    # inheriting alt_page[:1500] + pg1_page[1500:].
                    j_third_pgno_only_mix = bytearray(j_after_nonce2)
                    struct.pack_into(">I", j_third_pgno_only_mix, 12, nonce3)
                    struct.pack_into(">I", j_third_pgno_only_mix, sector_size, third_pgno)
                    j_third_pgno_only_mix[sector_size + 4 : sector_size + 4 + 1500] = alt_page[:1500]

                    # Stop point (m): 3rd attempt returning to pgno1 over alt_page slice
                    # (pg1_page[:100] + alt_page[100:500] + pg1_page[500:]).
                    j_third_return_pg1 = bytearray(j_after_nonce2)
                    struct.pack_into(">I", j_third_return_pg1, 12, nonce3)
                    struct.pack_into(">I", j_third_return_pg1, sector_size, pgno1)
                    j_third_return_pg1[sector_size + 4 + 100 : sector_size + 4 + 500] = alt_page[100:500]

                    # Stop point (n): 3rd attempt returning to pgno1 with only an 8-byte slice of
                    # alt_page exposed between pg1_page[:504] and pg1_page[512:].
                    j_third_return_8b = bytearray(j_after_nonce2)
                    struct.pack_into(">I", j_third_return_8b, 12, nonce3)
                    struct.pack_into(">I", j_third_return_8b, sector_size, pgno1)
                    j_third_return_8b[sector_size + 4 + 504 : sector_size + 4 + 512] = alt_page[504:512]

                    for label, reused_j in (
                        ("after-new-nonce", bytes(j_after_nonce2)),
                        ("after-alt-pgno", bytes(j_after_alt_pgno)),
                        ("mid-alt-page", bytes(j_mid_alt_page)),
                        ("full-alt-page-stale-cksum", bytes(j_full_alt_page)),
                        ("partial-cksum-overwrite", bytes(j_partial_cksum)),
                        ("short-eof-mid-cksum", bytes(j_short_mid_cksum)),
                        ("short-eof-alt-pgno", bytes(j_short_alt_pgno)),
                        ("short-eof-8b-alt-pgno", bytes(j_short_8b_alt_pgno)),
                        ("short-eof-8b-split", bytes(j_short_8b_split)),
                        ("full-tail-lt-16b-diff", bytes(j_tail_lt16)),
                        ("third-attempt-3-pages", bytes(j_third_3pages)),
                        ("third-attempt-pgno-only-mix", bytes(j_third_pgno_only_mix)),
                        ("third-attempt-return-pg1", bytes(j_third_return_pg1)),
                        ("third-attempt-return-pg1-8b-slice", bytes(j_third_return_8b)),
                    ):
                        for mode in ("check-only", "startup", "live"):
                            pdb = ws / f"projects-{label}-{mode}.db"
                            pj = pdb.with_name(pdb.name + "-journal")
                            pdb.write_bytes(orig_db)
                            pj.write_bytes(reused_j)
                            if mode == "check-only":
                                self.assertEqual(self.helper.reconcile_databases(ws, [pdb], check_only=True), [])
                            elif mode == "startup":
                                self.assertEqual(self.helper.reconcile_databases(ws, [pdb], check_only=False), [])
                            else:
                                self.assertFalse(self.helper.ensure_store_delete_for_nfs(pdb))
                            # Committed rows survive and a normal DELETE-mode write cleans up the cold journal.
                            vc = sqlite3.connect(str(pdb), isolation_level=None)
                            try:
                                self.assertEqual(vc.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 19)
                                self.assertEqual(
                                    vc.execute("SELECT name FROM projects WHERE id = 1").fetchone()[0], "proj-1"
                                )
                                vc.execute("UPDATE projects SET name = 'after-retry' WHERE id = 1")
                                self.assertEqual(
                                    vc.execute("SELECT name FROM projects WHERE id = 1").fetchone()[0], "after-retry"
                                )
                            finally:
                                vc.close()
                            _assert_delete_on_disk(self, pdb)

                    # Tampered/unrelated full-length tails after a zero-magic header must still fail closed.
                    bad_flipped = bytearray(j_after_nonce2)
                    bad_flipped[sector_size + 4 + 17] ^= 0xFF
                    bad_unrelated = bytearray(j_after_nonce2)
                    bad_unrelated[sector_size + 4 : sector_size + 4 + page_size] = b"U" * page_size
                    bad_pgno = bytearray(j_after_nonce2)
                    struct.pack_into(">I", bad_pgno, sector_size, init_db_size + 5)
                    bad_init_size = bytearray(j_after_nonce2)
                    struct.pack_into(">I", bad_init_size, 16, init_db_size + 1)
                    bad_short_8b = bytearray(j_short_8b_alt_pgno)
                    bad_short_8b[sector_size + 4 : sector_size + 4 + 8] = b"UNRELATE"
                    bad_short_4b = bytearray(j1[: sector_size + 4 + 4])
                    struct.pack_into(">I", bad_short_4b, 12, nonce2)
                    bad_short_4b[sector_size + 4 : sector_size + 4 + 4] = b"XXXX"

                    for bad_label, bad_j in (
                        ("flipped-page-byte", bytes(bad_flipped)),
                        ("unrelated-page-fill", bytes(bad_unrelated)),
                        ("out-of-range-pgno", bytes(bad_pgno)),
                        ("wrong-init-db-size", bytes(bad_init_size)),
                        ("short-8b-unrelated", bytes(bad_short_8b)),
                        ("short-4b-unrelated", bytes(bad_short_4b)),
                    ):
                        bdb = ws / f"bad-reused-{bad_label}.db"
                        bj = bdb.with_name(bdb.name + "-journal")
                        bdb.write_bytes(orig_db)
                        bj.write_bytes(bad_j)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.reconcile_databases(ws, [bdb], check_only=False)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bj.read_bytes(), bad_j)

                    # Exact A -> B -> A shared-prefix retry: two real primary pages A and B agree
                    # through offset 503 and differ thereafter (no other matching page); Attempt 1
                    # wrote A before checksum, Attempt 2 overwrote B[:512], Attempt 3 wrote pgno=A
                    # and stopped. Must recover at check-only, startup, and live opens.
                    aba_seed = root / "aba-shared-prefix-seed.db"
                    caba = sqlite3.connect(str(aba_seed), isolation_level=None)
                    try:
                        caba.execute("PRAGMA page_size=4096")
                        caba.execute("PRAGMA journal_mode=DELETE")
                        caba.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, data BLOB)")
                        # Two overflow pages agreeing byte-for-byte on [0:504) and differing on [504:4096).
                        caba.execute("INSERT INTO blobs VALUES (1, ?)", (b"X" * 4000 + b"P" * 1076 + b"A" * 3500,))
                        caba.execute("INSERT INTO blobs VALUES (2, ?)", (b"X" * 4000 + b"P" * 1076 + b"B" * 3500,))
                    finally:
                        caba.close()
                    aba_orig = aba_seed.read_bytes()
                    aba_pages = len(aba_orig) // 4096
                    aba_pair = None
                    for i in range(1, aba_pages + 1):
                        pi = aba_orig[(i - 1) * 4096 : i * 4096]
                        for j in range(i + 1, aba_pages + 1):
                            pj = aba_orig[(j - 1) * 4096 : j * 4096]
                            k = 0
                            while k < 4096 and pi[k] == pj[k]:
                                k += 1
                            if k == 504:
                                aba_pair = (i, j, pi, pj)
                                break
                        if aba_pair is not None:
                            break
                    self.assertIsNotNone(aba_pair, "expected two pages agreeing strictly through offset 503")
                    pg_a, pg_b, page_a, page_b = aba_pair
                    self.assertEqual(page_a[:504], page_b[:504])
                    self.assertNotEqual(page_a[504:512], page_b[504:512])
                    self.assertNotEqual(page_a[512:], page_b[512:])
                    aba_hdr = (b"\x00" * 8) + struct.pack(">IIIII", 0, 0x99887766, aba_pages, 512, 4096)
                    aba_hdr += b"\x00" * (512 - len(aba_hdr))
                    aba_rec = struct.pack(">I", pg_a) + (page_b[:512] + page_a[512:]) + struct.pack(">I", 0xCAFEBABE)
                    for aba_mode in ("check-only", "startup", "live"):
                        adb = ws / f"aba-shared-prefix-{aba_mode}.db"
                        adb.write_bytes(aba_orig)
                        adb.with_name(adb.name + "-journal").write_bytes(aba_hdr + aba_rec)
                        if aba_mode == "check-only":
                            self.assertEqual(self.helper.reconcile_databases(ws, [adb], check_only=True), [])
                        elif aba_mode == "startup":
                            self.assertEqual(self.helper.reconcile_databases(ws, [adb], check_only=False), [])
                        else:
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(adb))
                        va = sqlite3.connect(str(adb), isolation_level=None)
                        try:
                            self.assertEqual(va.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 2)
                            va.execute("INSERT INTO blobs VALUES (3, ?)", (b"ok",))
                        finally:
                            va.close()
                        _assert_delete_on_disk(self, adb)

                    # Three-page A -> B -> A with distractor page C: interrupted writes leave a
                    # 512-byte middle span from B between A[:100] and A[612:] where only the
                    # final byte of B's span differs from A (offset 611), while committed page C
                    # matches [611:613) (winning over B at offset 611) and only A supplies [613:].
                    # Unconstrained greedy interval covering must still let A supply the suffix
                    # across check-only, startup, and live opens without touching unverified files.
                    abac_seed = root / "abac-distractor-seed.db"
                    cabac = sqlite3.connect(str(abac_seed), isolation_level=None)
                    try:
                        cabac.execute("PRAGMA page_size=4096")
                        cabac.execute("PRAGMA journal_mode=DELETE")
                        cabac.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, data BLOB)")
                        abac_pad = b"X" * 4576
                        cabac.execute("INSERT INTO blobs VALUES (1, ?)", (abac_pad + b"Q" * 96 + b"M" * 511 + b"A" * 3485,))
                        cabac.execute("INSERT INTO blobs VALUES (2, ?)", (abac_pad + b"R" * 96 + b"M" * 511 + b"B" * 3485,))
                        cabac.execute("INSERT INTO blobs VALUES (3, ?)", (abac_pad + b"C" * 607 + b"BA" + b"C" * 3483,))
                    finally:
                        cabac.close()
                    abac_orig = abac_seed.read_bytes()
                    abac_pages = len(abac_orig) // 4096
                    abac_map = {
                        i: abac_orig[(i - 1) * 4096 : i * 4096] for i in range(1, abac_pages + 1)
                    }
                    p_a = next(i for i, d in abac_map.items() if d[100:611] == b"M" * 511 and d[611:613] == b"AA")
                    p_b = next(i for i, d in abac_map.items() if d[100:611] == b"M" * 511 and d[611:613] == b"BB")
                    p_c = next(i for i, d in abac_map.items() if d[610:614] == b"CBAC")
                    abac_j_data = abac_map[p_a][:100] + abac_map[p_b][100:612] + abac_map[p_a][612:]
                    self.assertEqual(abac_map[p_a][:611], abac_j_data[:611])
                    self.assertEqual(abac_map[p_b][100:612], abac_j_data[100:612])
                    self.assertEqual(abac_map[p_c][611:613], abac_j_data[611:613])
                    self.assertEqual(
                        [i for i, d in abac_map.items() if d[613:] == abac_j_data[613:]],
                        [p_a],
                    )
                    abac_hdr = (b"\x00" * 8) + struct.pack(">IIIII", 0, 0x13572468, abac_pages, 512, 4096)
                    abac_hdr += b"\x00" * (512 - len(abac_hdr))
                    abac_rec = struct.pack(">I", p_a) + abac_j_data + struct.pack(">I", 0xBEEFCAFE)
                    for abac_mode in ("check-only", "startup", "live"):
                        cdb_abac = ws / f"abac-distractor-{abac_mode}.db"
                        cdb_abac.write_bytes(abac_orig)
                        cdb_abac.with_name(cdb_abac.name + "-journal").write_bytes(abac_hdr + abac_rec)
                        if abac_mode == "check-only":
                            self.assertEqual(self.helper.reconcile_databases(ws, [cdb_abac], check_only=True), [])
                        elif abac_mode == "startup":
                            self.assertEqual(self.helper.reconcile_databases(ws, [cdb_abac], check_only=False), [])
                        else:
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(cdb_abac))
                        vc_abac = sqlite3.connect(str(cdb_abac), isolation_level=None)
                        try:
                            self.assertEqual(vc_abac.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], 3)
                            vc_abac.execute("INSERT INTO blobs VALUES (4, ?)", (b"after-abac",))
                        finally:
                            vc_abac.close()
                        _assert_delete_on_disk(self, cdb_abac)

                    # Large DB (> 4096 pages): cross-page cold-journal fallback must stream past
                    # page 4096 without truncating the scan.
                    big_db = root / "big-reused-presync.db"
                    cb = sqlite3.connect(str(big_db), isolation_level=None)
                    try:
                        cb.execute("PRAGMA page_size=512")
                        cb.execute("PRAGMA journal_mode=DELETE")
                        cb.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, body TEXT)")
                        cb.execute("BEGIN")
                        for i in range(4600):
                            cb.execute("INSERT INTO big VALUES (?, ?)", (i, f"row-{i}-" + ("q" * 400)))
                        cb.execute("COMMIT")
                    finally:
                        cb.close()
                    big_orig = big_db.read_bytes()
                    cb2 = sqlite3.connect(str(big_db), isolation_level=None)
                    try:
                        cb2.execute("BEGIN EXCLUSIVE")
                        cb2.execute("UPDATE big SET body = ? WHERE id = 4599", ("z" * 400,))
                        j_big = big_db.with_name(big_db.name + "-journal").read_bytes()
                        cb2.execute("ROLLBACK")
                    finally:
                        cb2.close()
                    b_sec = struct.unpack_from(">I", j_big, 20)[0]
                    b_pgno1 = struct.unpack_from(">I", j_big, b_sec)[0]
                    b_nonce1 = struct.unpack_from(">I", j_big, 12)[0]
                    self.assertGreater(b_pgno1, 4096)
                    j_big_reused = bytearray(j_big[: b_sec + 4 + 512 + 4])
                    struct.pack_into(">I", j_big_reused, 12, (b_nonce1 ^ 0x55555555) & 0xFFFFFFFF)
                    struct.pack_into(">I", j_big_reused, b_sec, 1)
                    big_target = ws / "big-reused.db"
                    big_target.write_bytes(big_orig)
                    big_target.with_name(big_target.name + "-journal").write_bytes(bytes(j_big_reused))
                    self.assertEqual(self.helper.reconcile_databases(ws, [big_target], check_only=False), [])

                    # Zero-tail page overwritten mid-page by a cross-page retry must also succeed.
                    # Creating an empty table deterministically allocates a B-tree leaf page whose
                    # bytes [8:4096] are strictly 0x00 across all SQLite versions and secure_delete modes.
                    zt_db = root / "zero-tail-reused.db"
                    cz = sqlite3.connect(str(zt_db), isolation_level=None)
                    try:
                        cz.execute("PRAGMA journal_mode=DELETE")
                        cz.execute("PRAGMA secure_delete=ON")
                        cz.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
                        cz.execute("CREATE TABLE empty_t (x INT)")
                        for i in range(1, 30):
                            cz.execute("INSERT INTO t VALUES (?, ?)", (i, "e" * 500))
                        cz.execute("DELETE FROM t WHERE id > 2")
                    finally:
                        cz.close()
                    zt_orig = zt_db.read_bytes()
                    zero_tail_pg = next(
                        pno
                        for pno in range(1, len(zt_orig) // 4096 + 1)
                        if not any(zt_orig[(pno - 1) * 4096 + 200 : pno * 4096])
                    )
                    other_pg = 1 if zero_tail_pg != 1 else 2
                    z_page = zt_orig[(zero_tail_pg - 1) * 4096 : zero_tail_pg * 4096]
                    o_page = zt_orig[(other_pg - 1) * 4096 : other_pg * 4096]
                    hdr_z = (b"\x00" * 8) + struct.pack(">IIIII", 0, 0x77778888, len(zt_orig) // 4096, 512, 4096)
                    hdr_z += b"\x00" * (512 - len(hdr_z))
                    rec_z = struct.pack(">I", other_pg) + (o_page[:200] + z_page[200:]) + struct.pack(">I", 0xDEADBEEF)
                    zt_target = ws / "zero-tail-target.db"
                    zt_target.write_bytes(zt_orig)
                    zt_target.with_name(zt_target.name + "-journal").write_bytes(hdr_z + rec_z)
                    self.assertEqual(self.helper.reconcile_databases(ws, [zt_target], check_only=False), [])

                    # Populated DB (init_db_size > 0, n_page == 0) with truncated 2nd chained header (1..27B).
                    s1_n0 = self.helper._ROLLBACK_JOURNAL_MAGIC + struct.pack(
                        ">IIIII", 0, 0x11112222, init_db_size, sector_size, page_size
                    )
                    s1_n0 += b"\x00" * (sector_size - len(s1_n0))
                    s2_valid = (b"\x00" * 8) + struct.pack(">III", 0, 0x33334444, init_db_size)
                    for trunc_len in (4, 8, 12, 20):
                        tdb = ws / f"pop-npage0-trunc-{trunc_len}.db"
                        tdb.write_bytes(orig_db)
                        tdb.with_name(tdb.name + "-journal").write_bytes(s1_n0 + s2_valid[:trunc_len])
                        self.assertEqual(self.helper.reconcile_databases(ws, [tdb], check_only=True), [])
                    # Mismatched init_db_size in truncated 2nd header still fails closed.
                    bad_s2 = (b"\x00" * 8) + struct.pack(">III", 0, 0x33334444, init_db_size + 7)
                    bad_tdb = ws / "bad-pop-npage0-trunc.db"
                    bad_tdb.write_bytes(orig_db)
                    bad_tdb.with_name(bad_tdb.name + "-journal").write_bytes(s1_n0 + bad_s2)
                    with self.assertRaises(self.helper.RetainedWALError) as ctx:
                        self.helper.reconcile_databases(ws, [bad_tdb], check_only=False)
                    assert_ambiguous_guidance(ctx.exception)

                # 2. Large first transaction spilling page 2+ before page 1 is written leaves a non-empty
                #    primary with a zero-filled page 1 paired with a synced init_db_size=0 hot journal.
                #    Keep the real spilled primary bytes in the test and verify locked rollback across
                #    check_only, startup reconcile, staged import, and live open.
                with self.subTest(case="spilled-initial-primary-zero-header-recovery"):
                    spill_seed = root / "spilled-first-txn.db"
                    csp = sqlite3.connect(str(spill_seed), isolation_level=None)
                    try:
                        csp.execute("PRAGMA journal_mode=DELETE")
                        csp.execute("PRAGMA cache_size=2")
                        csp.execute("BEGIN EXCLUSIVE")
                        csp.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, body TEXT)")
                        for i in range(40):
                            csp.execute("INSERT INTO big VALUES (?, ?)", (i, "s" * 3500))
                        spilled_db_bytes = spill_seed.read_bytes()
                        spilled_j_bytes = spill_seed.with_name(spill_seed.name + "-journal").read_bytes()
                        csp.execute("ROLLBACK")
                    finally:
                        csp.close()
                    spill_ps = struct.unpack_from(">I", spilled_j_bytes, 24)[0]
                    self.assertGreater(len(spilled_db_bytes), spill_ps)
                    self.assertEqual(spilled_db_bytes[:spill_ps], b"\x00" * spill_ps)
                    self.assertTrue(any(spilled_db_bytes[spill_ps:]))
                    self.assertEqual(spilled_j_bytes[:8], self.helper._ROLLBACK_JOURNAL_MAGIC)
                    self.assertEqual(struct.unpack_from(">I", spilled_j_bytes, 16)[0], 0)

                    # check_only validates without modifying disk.
                    cdb = ws / "spilled-check-only.db"
                    cj = cdb.with_name(cdb.name + "-journal")
                    cdb.write_bytes(spilled_db_bytes)
                    cj.write_bytes(spilled_j_bytes)
                    self.assertEqual(self.helper.reconcile_databases(ws, [cdb], check_only=True), [])
                    self.assertEqual(cdb.read_bytes(), spilled_db_bytes)
                    self.assertEqual(cj.read_bytes(), spilled_j_bytes)

                    # Startup reconcile & live open recover under exclusive lock, rolling primary back to 0 bytes.
                    for mode in ("startup", "live"):
                        sdb = ws / f"spilled-{mode}.db"
                        sj = sdb.with_name(sdb.name + "-journal")
                        sdb.write_bytes(spilled_db_bytes)
                        sj.write_bytes(spilled_j_bytes)
                        if mode == "startup":
                            self.assertEqual(self.helper.reconcile_databases(ws, [sdb], check_only=False), [])
                        else:
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(sdb))
                        self.assertEqual(sdb.stat().st_size, 0)
                        self.assertFalse(sj.exists())
                        # Subsequent normal SQLite write works cleanly in DELETE mode.
                        wc = sqlite3.connect(str(sdb), isolation_level=None)
                        try:
                            wc.execute("PRAGMA journal_mode=DELETE")
                            wc.execute("CREATE TABLE ok (x INT)")
                            wc.execute("INSERT INTO ok VALUES (7)")
                            self.assertEqual(wc.execute("SELECT x FROM ok").fetchall(), [(7,)])
                        finally:
                            wc.close()
                        _assert_delete_on_disk(self, sdb)

                    # Staged profile import also rolls back spilled initial primary cleanly.
                    staged = root / "staged-spilled-profile"
                    staged.mkdir()
                    (staged / "state.db").write_bytes(spilled_db_bytes)
                    (staged / "state.db-journal").write_bytes(spilled_j_bytes)
                    self.assertEqual(self.helper.prepare_imported_profile_for_nfs(staged), [])
                    self.assertEqual((staged / "state.db").stat().st_size, 0)
                    self.assertFalse((staged / "state.db-journal").exists())

                    # Interrupted EXCLUSIVE rollback restartability:
                    # (a) Our recovery sets PRAGMA journal_size_limit=0 so both 1-sector and 2-sector
                    #     spilled journals are truncated to 0 bytes (never zero-header non-empty) if
                    #     interrupted between SELECT 1 FROM sqlite_master and locking_mode=NORMAL/unlink.
                    spill_sec = struct.unpack_from(">I", spilled_j_bytes, 20)[0]
                    for j_label, j_variant in (
                        ("1sector", spilled_j_bytes[:spill_sec]),
                        ("2sector", spilled_j_bytes),
                    ):
                        idb = ws / f"spilled-interrupted-{j_label}.db"
                        ij = idb.with_name(idb.name + "-journal")
                        idb.write_bytes(spilled_db_bytes)
                        ij.write_bytes(j_variant)
                        observed_mid_state: list[tuple[int, int]] = []
                        real_connect_live = self.helper._connect_live_sqlite

                        class _InterruptBeforeNormalUnlock:
                            def __init__(self, inner):
                                self._inner = inner

                            def execute(self, sql, *args, **kwargs):
                                if sql.strip().upper() == "PRAGMA LOCKING_MODE=NORMAL":
                                    observed_mid_state.append((idb.stat().st_size, ij.stat().st_size if ij.exists() else -1))
                                    raise RuntimeError("simulated stop before locking_mode=NORMAL")
                                return self._inner.execute(sql, *args, **kwargs)

                            def close(self):
                                return self._inner.close()

                            def __getattr__(self, name):
                                return getattr(self._inner, name)

                        with mock.patch.object(
                            self.helper,
                            "_connect_live_sqlite",
                            side_effect=lambda *a, **kw: _InterruptBeforeNormalUnlock(real_connect_live(*a, **kw)),
                        ):
                            with self.assertRaises(self.helper.RetainedWALError):
                                self.helper.reconcile_databases(ws, [idb], check_only=False)
                        # Journal was truncated to 0 bytes (never a non-empty zeroed header) before unlock.
                        self.assertEqual(observed_mid_state, [(0, 0)])
                        self.assertEqual(idb.stat().st_size, 0)
                        # Next startup reconcile & live open restart cleanly regardless of whether close() unlinked ij.
                        self.assertEqual(self.helper.reconcile_databases(ws, [idb], check_only=True), [])
                        self.assertEqual(self.helper.reconcile_databases(ws, [idb], check_only=False), [])
                        self.assertFalse(self.helper.ensure_store_delete_for_nfs(idb))

                    # (b) An already-existing 2-sector journal whose first header sector was zeroed by
                    #     an external default-limit EXCLUSIVE rollback (with intact 2nd init_db_size=0
                    #     header sector) recovers cleanly and SQLite unlinks it, while arbitrary
                    #     all-zero files of any size stay rejected untouched.
                    self.assertGreaterEqual(len(spilled_j_bytes), spill_sec * 2)
                    zeroed_2sec_j = (b"\x00" * 28) + spilled_j_bytes[28:]
                    for z_mode in ("check-only", "startup", "live"):
                        zdb = ws / f"zeroed-2sec-{z_mode}.db"
                        zj = zdb.with_name(zdb.name + "-journal")
                        zdb.write_bytes(b"")
                        zj.write_bytes(zeroed_2sec_j)
                        if z_mode == "check-only":
                            self.assertEqual(self.helper.reconcile_databases(ws, [zdb], check_only=True), [])
                            self.assertEqual(zj.read_bytes(), zeroed_2sec_j)
                        elif z_mode == "startup":
                            self.assertEqual(self.helper.reconcile_databases(ws, [zdb], check_only=False), [])
                            self.assertFalse(zj.exists())
                        else:
                            self.assertFalse(self.helper.ensure_store_delete_for_nfs(zdb))
                            self.assertFalse(zj.exists())

                    for zero_len in (28, 512, 1024, 4096):
                        arb_db = ws / f"arbitrary-zero-{zero_len}.db"
                        arb_j = arb_db.with_name(arb_db.name + "-journal")
                        arb_db.write_bytes(b"")
                        arb_j.write_bytes(b"\x00" * zero_len)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.reconcile_databases(ws, [arb_db], check_only=False)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(arb_j.read_bytes(), b"\x00" * zero_len)

                    # Negative cases: unrelated companions or non-zero page-1 bytes must fail closed untouched.
                    presync_zero_j = (b"\x00" * 8) + spilled_j_bytes[8:]
                    nonzero_p1_start = b"X" + spilled_db_bytes[1:]
                    nonzero_p1_mid = spilled_db_bytes[:100] + b"Z" + spilled_db_bytes[101:]
                    for bad_label, db_data, suffix, comp_data in (
                        ("presync-zero-magic-journal", spilled_db_bytes, "-journal", presync_zero_j),
                        ("empty-journal", spilled_db_bytes, "-journal", b""),
                        ("unrelated-journal-text", spilled_db_bytes, "-journal", b"not-a-sqlite-journal"),
                        ("orphan-wal", spilled_db_bytes, "-wal", b""),
                        ("orphan-shm", spilled_db_bytes, "-shm", b""),
                        ("nonzero-page1-offset0", nonzero_p1_start, "-journal", spilled_j_bytes),
                        ("nonzero-page1-offset100", nonzero_p1_mid, "-journal", spilled_j_bytes),
                    ):
                        bdb = ws / f"bad-spilled-{bad_label}.db"
                        bc = bdb.with_name(bdb.name + suffix)
                        bdb.write_bytes(db_data)
                        bc.write_bytes(comp_data)
                        with self.assertRaises(self.helper.RetainedWALError) as ctx:
                            self.helper.reconcile_databases(ws, [bdb], check_only=False)
                        assert_ambiguous_guidance(ctx.exception)
                        self.assertEqual(bdb.read_bytes(), db_data)
                        self.assertEqual(bc.read_bytes(), comp_data)

    def test_governed_home_boundary_and_mount_device_retry_or_refusal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            scratch_dir = root / "local-scratch"
            submount_dir = home_dir / "scratch-mount"
            home_wal = home_dir / "workspace/board.db"
            scratch_wal = scratch_dir / "board.db"
            submount_wal = submount_dir / "board.db"
            persistent_wal = home_dir / "workspace/unverifiable.db"
            for db in (home_wal, scratch_wal, submount_wal, persistent_wal):
                _seed_wal_db(db)

            real_stat = os.stat
            submount_resolved = Path(os.path.realpath(submount_dir))
            home_wal_resolved = Path(os.path.realpath(home_wal))
            persistent_resolved = Path(os.path.realpath(persistent_wal))

            with mock.patch.dict(os.environ, env):
                self.assertTrue(self.helper.is_path_on_governed_home(home_wal))
                self.assertFalse(self.helper.is_path_on_governed_home(scratch_wal))
                self.assertFalse(self.helper.ensure_store_delete_for_nfs(scratch_wal))
                self.assertEqual(scratch_wal.read_bytes()[18], 2)

                # Different st_dev under HOME (e.g. an emptyDir submount) is excluded.
                def fake_submount_stat(p, *args, **kwargs):
                    st = real_stat(p, *args, **kwargs)
                    candidate = Path(os.path.abspath(os.fspath(p)))
                    if candidate == submount_resolved or candidate.is_relative_to(submount_resolved):
                        return os.stat_result((
                            st.st_mode, st.st_ino, st.st_dev + 99999, st.st_nlink,
                            st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                        ))
                    return st

                with mock.patch.object(self.helper.os, "stat", side_effect=fake_submount_stat):
                    self.assertFalse(self.helper.is_path_on_governed_home(submount_wal))
                    self.assertFalse(self.helper.ensure_store_delete_for_nfs(submount_wal))
                self.assertEqual(submount_wal.read_bytes()[18], 2)

                # Single transient stat failure on an in-HOME WAL store retries and converts.
                failed_once = {"done": False}

                def flaky_once_stat(p, *args, **kwargs):
                    if Path(os.path.abspath(os.fspath(p))) == home_wal_resolved and not failed_once["done"]:
                        failed_once["done"] = True
                        raise OSError("transient ESTALE")
                    return real_stat(p, *args, **kwargs)

                with mock.patch.object(self.helper.os, "stat", side_effect=flaky_once_stat):
                    self.assertTrue(self.helper.is_path_on_governed_home(home_wal))
                    self.assertTrue(self.helper.ensure_store_delete_for_nfs(home_wal))
                _assert_delete_on_disk(self, home_wal)

                # Persistent stat failure on an in-HOME store fails closed instead of returning False.
                def persistent_fail_stat(p, *args, **kwargs):
                    if Path(os.path.abspath(os.fspath(p))) == persistent_resolved:
                        raise OSError("persistent EIO")
                    return real_stat(p, *args, **kwargs)

                with mock.patch.object(self.helper.os, "stat", side_effect=persistent_fail_stat):
                    with self.assertRaisesRegex(ValueError, "cannot verify governed HOME mount device"):
                        self.helper.is_path_on_governed_home(persistent_wal)
                    with self.assertRaisesRegex(ValueError, "cannot verify governed HOME mount device"):
                        self.helper.ensure_store_delete_for_nfs(persistent_wal)
                self.assertEqual(persistent_wal.read_bytes()[18], 2)

    def test_intermittent_nfs_lookup_and_symlink_resolution_errors_retry_or_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            real_lstat = os.lstat
            real_readlink = os.readlink

            # 1. Intermittent lstat ESTALE on a live WAL store retries once and converts instead of treating it as absent.
            retry_db = home_dir / "workspace/retry-live.db"
            _seed_wal_db(retry_db)
            retry_db_abs = Path(os.path.abspath(os.fspath(retry_db)))
            seen_live_fail = {"done": False}

            def flaky_live_lstat(p, *args, **kwargs):
                if Path(os.path.abspath(os.fspath(p))) == retry_db_abs and not seen_live_fail["done"]:
                    seen_live_fail["done"] = True
                    raise OSError(116, "Stale file handle")
                return real_lstat(p, *args, **kwargs)

            with mock.patch.dict(os.environ, env), mock.patch.object(self.helper.os, "lstat", side_effect=flaky_live_lstat):
                self.assertTrue(self.helper.ensure_store_delete_for_nfs(retry_db))
            _assert_delete_on_disk(self, retry_db)

            # 2. Persistent lstat error on database OR its -wal sidecar fails closed on both live open and staged import
            #    (never masked as missing like Path.exists()).
            stuck_db = home_dir / "workspace/stuck-live.db"
            _seed_wal_db(stuck_db)
            stuck_db_wal = stuck_db.with_name(stuck_db.name + "-wal")
            stuck_wal_abs = Path(os.path.abspath(os.fspath(stuck_db_wal)))

            def fail_sidecar_lstat(p, *args, **kwargs):
                if Path(os.path.abspath(os.fspath(p))) == stuck_wal_abs:
                    raise PermissionError(13, "Permission denied")
                return real_lstat(p, *args, **kwargs)

            with mock.patch.dict(os.environ, env), mock.patch.object(self.helper.os, "lstat", side_effect=fail_sidecar_lstat):
                with self.assertRaisesRegex(ValueError, "cannot inspect stuck-live.db-wal"):
                    self.helper.ensure_store_delete_for_nfs(stuck_db)
            self.assertEqual(stuck_db.read_bytes()[18], 2)

            staged_root = root / "staged-estale"
            staged_state = staged_root / "state.db"
            _seed_wal_db(staged_state)
            staged_state_abs = Path(os.path.abspath(os.fspath(staged_state)))

            def fail_staged_lstat(p, *args, **kwargs):
                if Path(os.path.abspath(os.fspath(p))) == staged_state_abs:
                    raise OSError(116, "Stale file handle")
                return real_lstat(p, *args, **kwargs)

            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}), \
                    mock.patch.object(self.helper.os, "lstat", side_effect=fail_staged_lstat):
                with self.assertRaisesRegex(ValueError, "cannot inspect database path"):
                    self.helper.prepare_imported_profile_for_nfs(staged_root)
            self.assertEqual(staged_state.read_bytes()[18], 2)

            # 3. Ancestor symlink pointing into HOME: transient readlink error retries and resolves into HOME;
            #    persistent readlink/lstat error refuses fail-closed rather than treating the board as external.
            home_boards = home_dir / "boards"
            home_boards.mkdir(parents=True)
            linked_board = home_boards / "linked.db"
            _seed_wal_db(linked_board)
            external_alias = root / "alias-into-home"
            external_alias.symlink_to(home_boards)
            alias_board = external_alias / "linked.db"
            alias_abs = Path(os.path.abspath(os.fspath(external_alias)))

            # Persistent readlink failure must fail closed (not return False as if outside HOME).
            def persistent_fail_readlink(p, *args, **kwargs):
                if Path(os.path.abspath(os.fspath(p))) == alias_abs:
                    raise OSError(116, "Stale file handle")
                return real_readlink(p, *args, **kwargs)

            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.helper.os, "readlink", side_effect=persistent_fail_readlink):
                with self.assertRaisesRegex(ValueError, "cannot resolve database path"):
                    self.helper.is_path_on_governed_home(alias_board)
                with self.assertRaisesRegex(ValueError, "cannot resolve database path"):
                    self.helper.ensure_store_delete_for_nfs(alias_board)
            self.assertEqual(linked_board.read_bytes()[18], 2)

            # Single transient readlink failure retries, resolves symlink into HOME, and converts WAL -> DELETE.
            rl_failed = {"done": False}

            def flaky_once_readlink(p, *args, **kwargs):
                if Path(os.path.abspath(os.fspath(p))) == alias_abs and not rl_failed["done"]:
                    rl_failed["done"] = True
                    raise OSError(116, "Stale file handle")
                return real_readlink(p, *args, **kwargs)

            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.helper.os, "readlink", side_effect=flaky_once_readlink):
                self.assertTrue(self.helper.is_path_on_governed_home(alias_board))
                self.assertTrue(self.helper.ensure_store_delete_for_nfs(alias_board))
            _assert_delete_on_disk(self, linked_board)

    def test_live_store_checkpoint_database_error_fails_closed_without_sidecars(self):
        with tempfile.TemporaryDirectory() as directory:
            home_dir, _, env = self._make_home_fixture(Path(directory))
            live_err_db = home_dir / "workspace/live-err.db"
            _seed_wal_db(live_err_db)
            self.assertFalse(live_err_db.with_name(live_err_db.name + "-wal").exists())

            class _FailingCheckpointConn:
                def __init__(self):
                    self.statements = []

                def execute(self, sql, *args, **kwargs):
                    self.statements.append(sql)
                    cur = mock.MagicMock()
                    if sql == "PRAGMA journal_size_limit=0":
                        cur.fetchone.return_value = (0,)
                        return cur
                    if sql == "PRAGMA locking_mode=EXCLUSIVE":
                        cur.fetchone.return_value = ("exclusive",)
                        return cur
                    if sql == "PRAGMA journal_mode":
                        cur.fetchone.return_value = ("wal",)
                        return cur
                    if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
                        raise sqlite3.DatabaseError("database disk image is malformed")
                    return cur

                def close(self):
                    pass

            conn_spy = _FailingCheckpointConn()
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.helper.sqlite3, "connect", return_value=conn_spy):
                with self.assertRaisesRegex(ValueError, "exclusive conversion failed: database disk image is malformed"):
                    self.helper.ensure_store_delete_for_nfs(live_err_db)
            self.assertIn("PRAGMA locking_mode=EXCLUSIVE", conn_spy.statements)
            self.assertLess(
                conn_spy.statements.index("PRAGMA locking_mode=EXCLUSIVE"),
                conn_spy.statements.index("PRAGMA journal_mode"),
            )

    def test_optional_memory_fallback_directories_skip_without_sidecars_and_reject_anomalies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            opt_root = root / "optional-fallback"
            opt_root.mkdir()
            (opt_root / "response_store.db").mkdir()
            (opt_root / "runs_idempotency.db").mkdir()
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                self.assertEqual(self.helper.prepare_imported_profile_for_nfs(opt_root), [])

            opt_wal = opt_root / "response_store.db-wal"
            opt_wal.write_bytes(b"orphan-response-wal")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    self.helper.prepare_imported_profile_for_nfs(opt_root)
            self.assertEqual(opt_wal.read_bytes(), b"orphan-response-wal")
            opt_wal.unlink()

            sym_root = root / "optional-symlink"
            sym_root.mkdir()
            target_dir = root / "external-dir"
            target_dir.mkdir()
            (sym_root / "response_store.db").symlink_to(target_dir)
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "database path is a symlink"):
                    self.helper.prepare_imported_profile_for_nfs(sym_root)

            req_dir_root = root / "required-dir"
            req_dir_root.mkdir()
            (req_dir_root / "state.db").mkdir()
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "database path is not a regular file"):
                    self.helper.prepare_imported_profile_for_nfs(req_dir_root)

    def test_directory_symlink_with_parent_traversal_preserves_posix_resolution_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            home_workspace = home_dir / "workspace"
            home_sub = home_workspace / "sub"
            home_sub.mkdir(parents=True)
            scratch_dir = root / "local-scratch"
            scratch_sub = scratch_dir / "sub"
            scratch_sub.mkdir(parents=True)
            submount_dir = home_dir / "scratch-mount"
            submount_dir.mkdir(parents=True)

            home_board = home_workspace / "board.db"
            scratch_board = scratch_dir / "board.db"
            _seed_wal_db(home_board, "on-home")
            _seed_wal_db(scratch_board, "on-scratch")

            # Directory symlink on scratch pointing into HOME/workspace/sub; `../board.db` resolves to
            # HOME/workspace/board.db under POSIX open(), whereas os.path.abspath collapses it to scratch/board.db.
            scratch_to_home = scratch_dir / "link-to-home-sub"
            scratch_to_home.symlink_to(home_sub)
            board_via_scratch_symlink = scratch_to_home / ".." / "board.db"

            # Same pattern starting from a different-st_dev submount inside HOME.
            submount_to_home = submount_dir / "link-to-home-sub"
            submount_to_home.symlink_to(home_sub)
            board_via_submount_symlink = submount_to_home / ".." / "board.db"

            # Reverse: directory symlink inside HOME pointing into scratch/sub; `../board.db` resolves to scratch/board.db.
            home_to_scratch = home_workspace / "link-to-scratch-sub"
            home_to_scratch.symlink_to(scratch_sub)
            board_via_home_symlink = home_to_scratch / ".." / "board.db"

            real_stat = os.stat
            submount_resolved = Path(os.path.realpath(submount_dir))
            scratch_resolved = Path(os.path.realpath(scratch_dir))

            def fake_distinct_mount_stat(p, *args, **kwargs):
                st = real_stat(p, *args, **kwargs)
                candidate = Path(os.path.realpath(os.fspath(p)))
                if (
                    candidate == submount_resolved
                    or candidate.is_relative_to(submount_resolved)
                    or candidate == scratch_resolved
                    or candidate.is_relative_to(scratch_resolved)
                ):
                    return os.stat_result((
                        st.st_mode, st.st_ino, st.st_dev + 77777, st.st_nlink,
                        st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                    ))
                return st

            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(self.helper.os, "stat", side_effect=fake_distinct_mount_stat):
                self.assertTrue(self.helper.is_path_on_governed_home(board_via_scratch_symlink))
                self.assertTrue(self.helper.is_path_on_governed_home(board_via_submount_symlink))
                self.assertFalse(self.helper.is_path_on_governed_home(board_via_home_symlink))

                # Relative path with directory symlink + '..' from scratch cwd also resolves to HOME.
                prev_cwd = os.getcwd()
                try:
                    os.chdir(scratch_dir)
                    self.assertTrue(self.helper.is_path_on_governed_home(Path("link-to-home-sub/../board.db")))
                finally:
                    os.chdir(prev_cwd)

                # Converting through the scratch symlink + '..' converts home_board and leaves scratch_board untouched.
                self.assertTrue(self.helper.ensure_store_delete_for_nfs(board_via_scratch_symlink))
                _assert_delete_on_disk(self, home_board)
                self.assertEqual(scratch_board.read_bytes()[18], 2)

                # Re-seed home_board in WAL and verify submount symlink + '..' also converts it.
                _seed_wal_db(home_board, "on-home-2")
                self.assertTrue(self.helper.ensure_store_delete_for_nfs(board_via_submount_symlink))
                _assert_delete_on_disk(self, home_board)

                # Reverse symlink into scratch does not convert scratch_board.
                self.assertFalse(self.helper.ensure_store_delete_for_nfs(board_via_home_symlink))
                self.assertEqual(scratch_board.read_bytes()[18], 2)

    def test_strict_managed_policy_enforces_delete_on_nfs_home_and_preserves_verified_non_nfs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home_dir, _, env = self._make_home_fixture(root)
            home_real = os.path.realpath(home_dir)
            scratch_dir = root / "scratch"
            scratch_dir.mkdir()
            scratch_real = os.path.realpath(scratch_dir)
            home_db = home_dir / "workspace/new.db"
            scratch_db = scratch_dir / "new.db"

            missing_managed = root / "missing-managed"
            bad_managed = root / "bad-managed"
            bad_managed.mkdir()
            (bad_managed / "config.yaml").write_text(":::invalid: [yaml\n", encoding="utf-8")
            non_nfs_managed = root / "non-nfs-managed"
            non_nfs_managed.mkdir()
            (non_nfs_managed / "config.yaml").write_text("webapp:\n  enabled: true\n", encoding="utf-8")
            delete_managed = root / "delete-managed"
            delete_managed.mkdir()
            (delete_managed / "config.yaml").write_text("database:\n  journal_mode: delete\n", encoding="utf-8")

            ext4_mountinfo = root / "mountinfo-ext4"
            ext4_mountinfo.write_text("28 1 8:17 / / rw - ext4 /dev/root rw\n", encoding="utf-8")
            nfs_home_mountinfo = root / "mountinfo-nfs-home"
            nfs_home_mountinfo.write_text(
                f"28 1 8:17 / / rw - ext4 /dev/root rw\n"
                f"29 28 0:55 / {home_real} rw - nfs4 nfs.example:/exports/home rw\n",
                encoding="utf-8",
            )
            nfs_scratch_mountinfo = root / "mountinfo-nfs-scratch"
            nfs_scratch_mountinfo.write_text(
                f"28 1 8:17 / / rw - ext4 /dev/root rw\n"
                f"30 28 0:56 / {scratch_real} rw - nfs4 nfs.example:/exports/scratch rw\n",
                encoding="utf-8",
            )
            autofs_mountinfo = root / "mountinfo-autofs"
            autofs_mountinfo.write_text(
                f"28 1 8:17 / / rw - ext4 /dev/root rw\n"
                f"31 28 0:57 / {home_real} rw - autofs systemd-1 rw\n",
                encoding="utf-8",
            )
            missing_mountinfo = str(root / "no-mountinfo")

            # 1. With CETIRUN_HERMES_NFS_HOME=true and unreadable managed config:
            #    - files on governed HOME enforce DELETE;
            #    - files verified off governed HOME on local scratch preserve native handling (None);
            #    - external files sitting on their own NFS mount still enforce DELETE;
            #    - external files whose mount cannot be verified (unreadable mountinfo or autofs)
            #      fail closed instead of being treated as local;
            #    - uncertain in-HOME stat errors fail closed (RetainedWALError).
            autofs_scratch_mountinfo = root / "mountinfo-autofs-scratch"
            autofs_scratch_mountinfo.write_text(
                f"28 1 8:17 / / rw - ext4 /dev/root rw\n"
                f"32 28 0:58 / {scratch_real} rw - autofs systemd-1 rw\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {**env, "HERMES_MANAGED_DIR": str(missing_managed)}):
                with mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(ext4_mountinfo)):
                    self.assertEqual(self.helper.resolve_required_journal_mode(str(home_db)), "delete")
                    self.assertIsNone(self.helper.resolve_required_journal_mode(str(scratch_db)))
                    self.assertFalse(self.helper.ensure_store_delete_for_nfs(scratch_db))
                with mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(nfs_scratch_mountinfo)):
                    self.assertEqual(self.helper.resolve_required_journal_mode(str(scratch_db)), "delete")
                for uncertain_mi in (missing_mountinfo, str(autofs_scratch_mountinfo)):
                    with mock.patch.object(self.helper, "_MOUNTINFO_PATH", uncertain_mi):
                        self.assertEqual(self.helper.resolve_required_journal_mode(str(home_db)), "delete")
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "cannot verify filesystem mount type"):
                            self.helper.resolve_required_journal_mode(str(scratch_db))
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "cannot verify filesystem mount type"):
                            self.helper.ensure_store_delete_for_nfs(scratch_db)
                        with self.assertRaisesRegex(self.helper.RetainedWALError, "cannot verify filesystem mount type"):
                            self.helper.is_wal_store_for_nfs(scratch_db)
                real_stat = os.stat
                home_ws = home_dir / "workspace"
                home_ws.mkdir(parents=True, exist_ok=True)
                home_ws_real = Path(os.path.realpath(home_ws))

                def fail_home_ws_stat(p, *args, **kwargs):
                    if Path(os.path.realpath(os.fspath(p))) == home_ws_real:
                        raise OSError(116, "Stale file handle")
                    return real_stat(p, *args, **kwargs)

                with mock.patch.object(self.helper.os, "stat", side_effect=fail_home_ws_stat):
                    with self.assertRaisesRegex(ValueError, "cannot verify governed HOME mount device"):
                        self.helper.resolve_required_journal_mode(str(home_db))

            # 2. Without CETIRUN_HERMES_NFS_HOME and unreadable managed config:
            #    - verified non-NFS disk-backed Agent (ext4) preserves native handling;
            #    - actual nfs4 mount enforces DELETE;
            #    - uncertain mount boundary (unreadable mountinfo or autofs) fails closed.
            for bad_dir in (missing_managed, bad_managed):
                disk_env = {
                    "HOME": str(home_dir),
                    "HERMES_HOME": str(home_dir / ".hermes"),
                    "CETIRUN_HERMES_NFS_HOME": "",
                    "HERMES_MANAGED_DIR": str(bad_dir),
                }
                with self.subTest(bad_dir=bad_dir.name), mock.patch.dict(os.environ, disk_env):
                    with mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(ext4_mountinfo)):
                        self.assertFalse(self.helper.nfs_delete_enforced())
                        self.assertIsNone(self.helper.resolve_required_journal_mode(str(home_db)))
                    with mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(nfs_home_mountinfo)):
                        self.assertTrue(self.helper.nfs_delete_enforced())
                        self.assertEqual(self.helper.resolve_required_journal_mode(str(home_db)), "delete")
                        self.assertIsNone(self.helper.resolve_required_journal_mode(str(scratch_db)))
                    for uncertain_mi in (missing_mountinfo, str(autofs_mountinfo)):
                        with mock.patch.object(self.helper, "_MOUNTINFO_PATH", uncertain_mi):
                            with self.assertRaisesRegex(
                                sqlite3.OperationalError, "cannot read managed SQLite journal_mode policy"
                            ):
                                self.helper.nfs_delete_enforced()
                            with self.assertRaisesRegex(
                                sqlite3.OperationalError, "cannot read managed SQLite journal_mode policy"
                            ):
                                self.helper.resolve_required_journal_mode(str(home_db))

            # 3. Readable managed configs: non-NFS allows native handling; explicit delete scopes to governed HOME.
            with mock.patch.dict(os.environ, {
                "HOME": str(home_dir),
                "HERMES_HOME": str(home_dir / ".hermes"),
                "CETIRUN_HERMES_NFS_HOME": "",
                "HERMES_MANAGED_DIR": str(non_nfs_managed),
            }), mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(ext4_mountinfo)):
                self.assertFalse(self.helper.nfs_delete_enforced())
                self.assertIsNone(self.helper.resolve_required_journal_mode(str(home_db)))

            with mock.patch.dict(os.environ, {
                "HOME": str(home_dir),
                "HERMES_HOME": str(home_dir / ".hermes"),
                "CETIRUN_HERMES_NFS_HOME": "",
                "HERMES_MANAGED_DIR": str(delete_managed),
            }):
                with mock.patch.object(self.helper, "_MOUNTINFO_PATH", str(ext4_mountinfo)):
                    self.assertTrue(self.helper.nfs_delete_enforced())
                    self.assertEqual(self.helper.resolve_required_journal_mode(str(home_db)), "delete")
                    self.assertIsNone(self.helper.resolve_required_journal_mode(str(scratch_db)))
                with mock.patch.object(self.helper, "_MOUNTINFO_PATH", missing_mountinfo):
                    self.assertEqual(self.helper.resolve_required_journal_mode(str(home_db)), "delete")
                    with self.assertRaisesRegex(self.helper.RetainedWALError, "cannot verify filesystem mount type"):
                        self.helper.resolve_required_journal_mode(str(scratch_db))


def _find_helm() -> str | None:
    if os.environ.get("HELM_BIN"):
        return os.environ["HELM_BIN"]
    found = shutil.which("helm")
    if found:
        return found
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    candidate = cache_home / "cetirun/tools/helm"
    return str(candidate) if candidate.is_file() else None


def _render_nfs_hermes_chart() -> tuple[str, str]:
    helm = _find_helm()
    if not helm:
        raise RuntimeError("helm binary is required to render app/cetirun-chart")
    values = {
        "agentType": "hermes",
        "runtimeClassName": "kata-qemu",
        "aiGateway": {"enabled": True, "keySecretName": "synthetic-model-key"},
        "secrets": {
            "model": "synthetic-model",
            "apiBase": "http://gateway.example.com/v1",
            "existingSecret": "runtime-secret",
        },
        "hermes": {
            "env": {"HERMES_WEBAPP_PUBLIC_URL": "https://agents.example.com/ui/synthetic-agent"},
            "config": {"database": {"journal_mode": "delete"}},
        },
        "persistence": {
            "enabled": True,
            "existingClaim": "home-pvc",
            "useStatefulSetVolumeClaim": False,
        },
        "skills": {
            "shared": False,
            "existingClaim": "",
            "mountPath": "/home/vibe/.aks/skills",
            "npm": [],
            "clawHub": [],
        },
        "podAnnotations": {"sidecar.istio.io/inject": "false"},
        "networkPolicy": {"enabled": True},
        "sidecarScope": {"enabled": False},
        "execRestriction": {"enabled": False},
        "serviceAccount": {"automountServiceAccountToken": False},
        "sandboxWorkload": {
            "contractVersion": "v1",
            "executionHeld": False,
            "reconciled": True,
            "homeStorageNFS": True,
            "skillsMode": "empty",
            "podResources": {},
            "helperResources": {},
            "securityContext": {},
            "scratchSizeLimit": "1Gi",
            "ownerReferences": [{
                "apiVersion": "cetirun.microsoft.com/v1alpha1",
                "kind": "Agent",
                "name": "synthetic-agent",
                "uid": "synthetic-uid",
            }],
            "podLabels": {"cetirun.microsoft.com/sandbox": "synthetic"},
            "dnsConfig": {"nameservers": ["10.0.0.10"]},
            "identityVolumes": [],
            "identityMounts": [],
            "identityEnvironment": [],
            "objects": [{
                "apiVersion": "cilium.io/v2",
                "kind": "CiliumNetworkPolicy",
                "metadata": {"name": "synthetic-egress"},
            }],
        },
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as handle:
        json.dump(values, handle)
        values_path = Path(handle.name)
    try:
        result = subprocess.run(
            [helm, "template", "synthetic-agent", str(CHART), "-f", str(values_path)],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"helm template failed: {result.stderr}")
    finally:
        values_path.unlink(missing_ok=True)
    for chunk in result.stdout.split("\n---"):
        chunk = chunk.strip()
        if not chunk:
            continue
        doc = yaml.safe_load(chunk)
        if isinstance(doc, dict) and doc.get("kind") == "ConfigMap":
            data = doc.get("data") or {}
            if "hermes-managed.yaml" in data and "hermes-config.yaml" in data:
                return data["hermes-managed.yaml"], data["hermes-config.yaml"]
    raise RuntimeError("rendered chart missing hermes-managed.yaml / hermes-config.yaml")


@unittest.skipUnless(NATIVE_SOURCE, "set MEMORY_HERMES_SOURCE to the pinned, prepared Hermes source")
class NativeHermesNFSJournalModeTests(unittest.TestCase):
    def setUp(self):
        self.source = Path(NATIVE_SOURCE)
        if str(self.source) not in sys.path:
            sys.path.insert(0, str(self.source))
        import cron.delivery_queue as cron_delivery_queue
        import cron.executions as cron_executions
        import cron.notepad as cron_notepad
        import hermes_cli.config as hermes_config
        import hermes_cli.managed_scope as managed_scope
        import hermes_state
        import hermes_state_wal

        self.cron_delivery_queue = cron_delivery_queue
        self.cron_executions = cron_executions
        self.cron_notepad = cron_notepad
        self.hermes_config = hermes_config
        self.managed_scope = managed_scope
        self.hermes_state = hermes_state
        self.hermes_state_wal = hermes_state_wal

    def _reset_caches(self):
        self.managed_scope.invalidate_managed_cache()
        if hasattr(self.hermes_config, "_LOAD_CONFIG_CACHE"):
            self.hermes_config._LOAD_CONFIG_CACHE.clear()

    def _prepare_patched_native_env(self, root: Path):
        """Render NFS managed config and load all four patched Hermes modules into root without mutating source."""
        managed_yaml, _ = _render_nfs_hermes_chart()
        patcher = _load_module("native_apply_nfs_sqlite", SQLITE_PATCHER)
        compat_mod = _load_module("cetirun_compat.nfs_sqlite", SQLITE_HELPER)
        compat_pkg = types.ModuleType("cetirun_compat")
        compat_pkg.nfs_sqlite = compat_mod

        patched_sources = {}
        for rel, _, _ in patcher.TARGETS:
            original = (self.source / rel).read_text(encoding="utf-8")
            patched = patcher.prepare_patch(rel, original)
            self.assertEqual(patcher.prepare_patch(rel, patched), patched)
            patched_sources[rel] = patched

        def load_patched(mod_name: str, rel: str, filename: str):
            file_path = root / filename
            file_path.write_text(patched_sources[rel], encoding="utf-8")
            return _load_module(mod_name, file_path)

        state_wal = load_patched("cetirun_patched_hermes_state_wal", "hermes_state_wal.py", "patched_hermes_state_wal.py")
        state_dbfile = load_patched(
            "cetirun_patched_hermes_state_dbfile", "hermes_state_dbfile.py", "patched_hermes_state_dbfile.py"
        )
        with mock.patch.dict(
            sys.modules,
            {
                "cetirun_compat": compat_pkg,
                "cetirun_compat.nfs_sqlite": compat_mod,
                "hermes_state_wal": state_wal,
                "hermes_state_dbfile": state_dbfile,
            },
        ):
            state_mod = load_patched("cetirun_patched_hermes_state", "hermes_state.py", "patched_hermes_state.py")

        modules = {
            "compat_pkg": compat_pkg,
            "compat_mod": compat_mod,
            "profiles": load_patched("cetirun_patched_hermes_profiles", "hermes_cli/profiles.py", "patched_profiles.py"),
            "sqlite_util": load_patched("cetirun_patched_sqlite_util", "hermes_cli/sqlite_util.py", "patched_sqlite_util.py"),
            "plugin_storage": load_patched("cetirun_patched_plugin_storage", "plugins/plugin_storage.py", "patched_plugin_storage.py"),
            "kanban_connect": load_patched("cetirun_patched_kanban_connect", "hermes_cli/kanban_db_connect.py", "patched_kanban_db_connect.py"),
            "state_wal": state_wal,
            "state_dbfile": state_dbfile,
            "state": state_mod,
        }
        home = root / "home"
        hermes_dir = home / ".hermes"
        managed_dir = root / "managed"
        for folder in (hermes_dir, managed_dir):
            folder.mkdir(parents=True, exist_ok=True)
        managed_cfg = managed_dir / "config.yaml"
        managed_cfg.write_text(managed_yaml, encoding="utf-8")
        managed_cfg.chmod(0o444)
        return modules, home, hermes_dir, managed_dir

    def _patched_sys_modules(self, modules: dict) -> dict:
        return {
            "cetirun_compat": modules["compat_pkg"],
            "cetirun_compat.nfs_sqlite": modules["compat_mod"],
            "hermes_cli.sqlite_util": modules["sqlite_util"],
            "hermes_state_wal": modules["state_wal"],
            "hermes_state_dbfile": modules["state_dbfile"],
            "hermes_state": modules["state"],
        }

    def test_rendered_managed_overlay_enforces_delete_for_converted_and_runtime_profiles(self):
        managed_yaml, generated_yaml = _render_nfs_hermes_chart()
        managed_parsed = yaml.safe_load(managed_yaml)
        self.assertEqual(managed_parsed.get("database"), {"journal_mode": "delete"})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            hermes_dir = home / ".hermes"
            managed_dir = root / "managed"
            config_dir = root / "config"
            secret_dir = root / "secrets"
            for folder in (hermes_dir, managed_dir, config_dir, secret_dir):
                folder.mkdir(parents=True)

            managed_cfg = managed_dir / "config.yaml"
            managed_cfg.write_text(managed_yaml, encoding="utf-8")
            managed_cfg.chmod(0o444)
            generated_cfg = config_dir / "hermes-config.yaml"
            generated_cfg.write_text(generated_yaml, encoding="utf-8")
            secret_env = secret_dir / "hermes.env"
            secret_env.write_text("API_SERVER_KEY=sk-dummy-test-key-1234\n", encoding="utf-8")

            # Seed an existing named profile ("work") with a real WAL-mode SessionDB (created with
            # pinned Hermes before NFS migration) and a read-only profile config omitting database.journal_mode.
            work_profile = hermes_dir / "profiles/work"
            work_profile.mkdir(parents=True)
            work_cfg = work_profile / "config.yaml"
            work_cfg_original = yaml.safe_dump({"preferences": {"theme": "light"}}, sort_keys=False)
            work_cfg.write_text(work_cfg_original, encoding="utf-8")
            work_cfg.chmod(0o444)
            work_db_path = work_profile / "state.db"

            # Exercise the container image's WAL-capable SQLite path (Hermes image ships SQLite 3.51.3+,
            # while host test runners may link 3.45.1 which Hermes avoids for the WAL-reset bug).
            absent_managed = str(root / "no-managed-dir")
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False):
                # Create the pre-migration WAL DBs (state.db + built-in cron stores) using real pinned Hermes without managed overlay.
                with mock.patch.dict(os.environ, {"HERMES_HOME": str(work_profile), "HERMES_MANAGED_DIR": absent_managed}):
                    self._reset_caches()
                    self.assertEqual(self.hermes_state_wal.resolve_journal_mode(), "wal")
                    legacy_db = self.hermes_state.SessionDB(db_path=work_db_path)
                    try:
                        legacy_db.create_session("pre-nfs-session", source="cli")
                        self.assertTrue(legacy_db._wal_active)
                    finally:
                        legacy_db.close()
                    exec_rec = self.cron_executions.create_execution("job-1", source="scheduler")
                    self.cron_delivery_queue.enqueue(exec_rec["id"], {"id": "job-1", "name": "daily"}, "hello")
                    self.cron_notepad.set_note("job-1", "cursor", "v1")

                work_cron_dbs = (
                    work_profile / "cron/executions.db",
                    work_profile / "cron/deliveries.db",
                    work_profile / "cron/notepad.db",
                )
                for db in (work_db_path, *work_cron_dbs):
                    hdr = db.read_bytes()[:20]
                    self.assertEqual((hdr[18], hdr[19]), (2, 2), f"expected pre-migration WAL on {db}")

                # Seed a read-only inactive profile directory requesting wal; init must succeed without mutating it.
                ro_profile = hermes_dir / "profiles/readonly-inactive"
                ro_profile.mkdir(parents=True)
                ro_cfg = ro_profile / "config.yaml"
                ro_cfg.write_text(yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8")
                ro_cfg.chmod(0o444)
                ro_profile.chmod(0o555)

                try:
                    # Optional response_store.db and runs_idempotency.db directories (with no sidecars)
                    # must not block NFS startup/check so their native constructors can reach :memory: fallback.
                    (hermes_dir / "response_store.db").mkdir()
                    (hermes_dir / "runs_idempotency.db").mkdir()

                    # Run CetiRun's real init-home helper with --nfs-home (apply + --check).
                    apply_env = {**os.environ, "PYTHONPATH": str(self.source)}
                    for extra in (
                        ["--config", str(generated_cfg), "--env", str(secret_env), "--nfs-home"],
                        ["--check", "--nfs-home"],
                    ):
                        result = subprocess.run(
                            [sys.executable, "-B", str(APPLY_HELPER), "--home", str(home), *extra],
                            env=apply_env,
                            capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)

                    # Profile config files were untouched; work/state.db and cron DBs were converted to DELETE.
                    self.assertEqual(work_cfg.read_text(encoding="utf-8"), work_cfg_original)
                    for db in (work_db_path, *work_cron_dbs):
                        _assert_delete_on_disk(self, db)

                    # Reopen the converted named-profile state.db and cron DBs through REAL pinned Hermes b200f5bc
                    # with HERMES_MANAGED_DIR pointing at the chart-rendered hermes-managed.yaml.
                    with mock.patch.dict(os.environ, {
                        "HERMES_HOME": str(work_profile),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                    }):
                        self._reset_caches()
                        self.assertEqual(self.hermes_state_wal.resolve_journal_mode(), "delete")
                        reopened = self.hermes_state.SessionDB(db_path=work_db_path)
                        try:
                            self.assertFalse(reopened._wal_active)
                            session = reopened.get_session("pre-nfs-session")
                            self.assertIsNotNone(session)
                        finally:
                            reopened.close()
                        self.assertIsNotNone(self.cron_executions.get_execution(exec_rec["id"]))
                        self.assertIsNotNone(self.cron_delivery_queue.get_status(exec_rec["id"]))
                        self.assertEqual(self.cron_notepad.get_note("job-1", "cursor"), "v1")
                        # Performing a write after reopen must keep DELETE mode on every cron store.
                        self.cron_notepad.set_note("job-1", "cursor", "v2")

                    for db in (work_db_path, *work_cron_dbs):
                        _assert_delete_on_disk(self, db)

                    # Simulate a brand-new profile created at runtime whose config.yaml explicitly asks
                    # for database.journal_mode=wal: the read-only managed overlay must override it to delete.
                    runtime_profile = hermes_dir / "profiles/runtime-wal"
                    runtime_profile.mkdir(parents=True)
                    (runtime_profile / "config.yaml").write_text(
                        yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
                    )
                    runtime_db_path = runtime_profile / "state.db"
                    with mock.patch.dict(os.environ, {
                        "HERMES_HOME": str(runtime_profile),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                    }):
                        self._reset_caches()
                        self.assertEqual(self.hermes_state_wal.resolve_journal_mode(), "delete")
                        fresh = self.hermes_state.SessionDB(db_path=runtime_db_path)
                        try:
                            fresh.create_session("runtime-profile-session", source="cli")
                            self.assertFalse(fresh._wal_active)
                        finally:
                            fresh.close()

                    conn = sqlite3.connect(str(runtime_db_path))
                    try:
                        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                    finally:
                        conn.close()
                    self.assertFalse(runtime_db_path.with_name("state.db-wal").exists())
                    self.assertFalse(runtime_db_path.with_name("state.db-shm").exists())

                    # Negative control: without HERMES_MANAGED_DIR, the same runtime-wal profile uses WAL.
                    control_profile = hermes_dir / "profiles/unmanaged-control"
                    control_profile.mkdir(parents=True)
                    (control_profile / "config.yaml").write_text(
                        yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
                    )
                    control_db_path = control_profile / "state.db"
                    with mock.patch.dict(os.environ, {
                        "HERMES_HOME": str(control_profile),
                        "HERMES_MANAGED_DIR": absent_managed,
                    }):
                        self._reset_caches()
                        self.assertEqual(self.hermes_state_wal.resolve_journal_mode(), "wal")
                        control = self.hermes_state.SessionDB(db_path=control_db_path)
                        try:
                            self.assertTrue(control._wal_active)
                        finally:
                            control.close()
                finally:
                    ro_profile.chmod(0o755)
                    ro_cfg.chmod(0o644)
                    work_cfg.chmod(0o644)

    def test_runtime_profile_import_plugin_db_and_workspace_kanban_board_on_nfs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            profiles_mod = modules["profiles"]
            plugin_storage_mod = modules["plugin_storage"]
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]

            archive_stage = root / "disk-export/exported-disk"
            archive_stage.mkdir(parents=True)
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                workspace_kanban = archive_stage / "workspace/project/kanban.db"
                workspace_other = archive_stage / "workspace/project/scratch.sqlite"
                plugin_active = archive_stage / "plugin-data/my-plugin/data.db"
                plugin_backup = archive_stage / "plugin-data/my-plugin/backup.sqlite"

                with mock.patch.dict(os.environ, {
                    "HERMES_HOME": str(archive_stage),
                    "HERMES_MANAGED_DIR": "",
                    "CETIRUN_HERMES_NFS_HOME": "",
                    "PYTEST_CURRENT_TEST": "unmanaged-seed",
                    "HERMES_KANBAN_DB": str(workspace_kanban),
                }):
                    self._reset_caches()
                    src_db = self.hermes_state.SessionDB(db_path=archive_stage / "state.db")
                    try:
                        src_db.create_session("disk-exported-session", source="cli")
                        self.assertTrue(src_db._wal_active)
                    finally:
                        src_db.close()
                    disk_exec = self.cron_executions.create_execution("disk-job", source="scheduler")
                    self.cron_delivery_queue.enqueue(disk_exec["id"], {"id": "disk-job", "name": "sync"}, "payload")
                    self.cron_notepad.set_note("disk-job", "last", "from-disk")

                    kb_conn = kanban_connect_mod.connect()
                    try:
                        kb_conn.execute(
                            "INSERT INTO tasks (id, title, status, created_at) VALUES ('t-1', 'from-disk', 'todo', 1700000000)"
                        )
                        kb_conn.commit()
                    finally:
                        kb_conn.close()

                    p_conn = plugin_storage_mod.plugin_db("my-plugin")
                    try:
                        p_conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                        p_conn.execute("INSERT INTO kv VALUES ('from', 'disk')")
                        p_conn.commit()
                    finally:
                        p_conn.close()

                _seed_wal_db(plugin_backup, "plugin-backup")
                _seed_wal_db(workspace_other, "workspace-scratch")
                for wal_db in (workspace_kanban, plugin_active, plugin_backup, workspace_other):
                    self.assertEqual(wal_db.read_bytes()[18], 2, f"expected WAL on {wal_db}")

                (archive_stage / "config.yaml").write_text(
                    yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
                )
                good_archive = root / "disk-profile.tar.gz"
                with tarfile.open(good_archive, "w:gz") as tar:
                    tar.add(archive_stage, arcname="exported-disk")

                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(hermes_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
                }):
                    self._reset_caches()
                    imported_dir = profiles_mod.import_profile(str(good_archive), name="imported-disk")

                expected_dbs = (
                    imported_dir / "state.db",
                    imported_dir / "cron/executions.db",
                    imported_dir / "cron/deliveries.db",
                    imported_dir / "cron/notepad.db",
                )
                for db in expected_dbs:
                    _assert_delete_on_disk(self, db)

                imported_plugin_active = imported_dir / "plugin-data/my-plugin/data.db"
                imported_plugin_backup = imported_dir / "plugin-data/my-plugin/backup.sqlite"
                imported_ws_kanban = imported_dir / "workspace/project/kanban.db"
                imported_ws_other = imported_dir / "workspace/project/scratch.sqlite"
                imported_plugin_backup.chmod(0o444)
                try:
                    self.assertEqual(imported_plugin_backup.read_bytes()[18], 2)
                    self.assertEqual(imported_ws_other.read_bytes()[18], 2)

                    with mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "HERMES_HOME": str(imported_dir),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(imported_ws_kanban),
                    }):
                        self._reset_caches()
                        reopened = self.hermes_state.SessionDB(db_path=imported_dir / "state.db")
                        try:
                            self.assertFalse(reopened._wal_active)
                            self.assertIsNotNone(reopened.get_session("disk-exported-session"))
                        finally:
                            reopened.close()
                        self.assertIsNotNone(self.cron_executions.get_execution(disk_exec["id"]))
                        self.assertIsNotNone(self.cron_delivery_queue.get_status(disk_exec["id"]))
                        self.assertEqual(self.cron_notepad.get_note("disk-job", "last"), "from-disk")

                        p_reopened = plugin_storage_mod.plugin_db("my-plugin")
                        try:
                            self.assertEqual(p_reopened.execute("SELECT k, v FROM kv").fetchall(), [("from", "disk")])
                            p_reopened.execute("INSERT INTO kv VALUES ('after', 'nfs')")
                            p_reopened.commit()
                        finally:
                            p_reopened.close()

                        kb_reopened = kanban_connect_mod.connect()
                        try:
                            rows = kb_reopened.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("t-1", "from-disk")])
                            kb_reopened.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('t-2', 'on-nfs', 'todo', 1700000001)"
                            )
                            kb_reopened.commit()
                        finally:
                            kb_reopened.close()

                    for db in (*expected_dbs, imported_plugin_active, imported_ws_kanban):
                        _assert_delete_on_disk(self, db)
                    self.assertEqual(imported_plugin_backup.read_bytes()[18], 2)
                    self.assertEqual(imported_ws_other.read_bytes()[18], 2)
                finally:
                    imported_plugin_backup.chmod(0o644)

    def test_locked_wal_kanban_board_on_nfs_home_refuses_writable_open(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]

            locked_board = home / "locked-workspace/kanban.db"
            locked_board.parent.mkdir(parents=True)
            blocker = sqlite3.connect(str(locked_board), isolation_level=None)
            try:
                blocker.execute("PRAGMA journal_mode=WAL")
                blocker.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
                blocker.execute("INSERT INTO tasks VALUES ('held')")
                blocker.execute("BEGIN")
                blocker.execute("SELECT COUNT(*) FROM tasks").fetchone()
                with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                        mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                        mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                        mock.patch.dict(os.environ, {
                            "HOME": str(home),
                            "HERMES_HOME": str(hermes_dir),
                            "HERMES_MANAGED_DIR": str(managed_dir),
                            "CETIRUN_HERMES_NFS_HOME": "true",
                            "HERMES_KANBAN_DB": str(locked_board),
                        }):
                    self._reset_caches()
                    with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                        kanban_connect_mod.connect()
                blocker.execute("COMMIT")
            finally:
                blocker.close()

    def test_live_reopen_preserves_linux_posix_fcntl_locks_on_plugin_and_kanban_stores(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            plugin_storage_mod = modules["plugin_storage"]
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]
            ws_kanban = home / "workspace/kanban.db"
            ws_kanban.parent.mkdir(parents=True)

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "HERMES_HOME": str(hermes_dir),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(ws_kanban),
                    }):
                self._reset_caches()
                p1 = plugin_storage_mod.plugin_db("lock-plugin")
                plugin_db_path = hermes_dir / "plugin-data/lock-plugin/data.db"
                try:
                    p1.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                    p1.commit()
                    p1.execute("BEGIN IMMEDIATE")
                    p1.execute("INSERT OR REPLACE INTO kv VALUES ('lock', 'held')")
                    self.assertFalse(_other_process_can_exclusive_lock(plugin_db_path))
                    p2 = plugin_storage_mod.plugin_db("lock-plugin")
                    p2.close()
                    self.assertFalse(
                        _other_process_can_exclusive_lock(plugin_db_path),
                        "second plugin_db() open released first connection's POSIX lock",
                    )
                    p1.rollback()
                finally:
                    p1.close()

                k1 = kanban_connect_mod.connect()
                try:
                    k1.execute("BEGIN IMMEDIATE")
                    k1.execute(
                        "INSERT OR REPLACE INTO tasks (id, title, status, created_at) "
                        "VALUES ('t-lock', 'held', 'todo', 1700000002)"
                    )
                    self.assertFalse(_other_process_can_exclusive_lock(ws_kanban))
                    k2 = kanban_connect_mod.connect()
                    k2.close()
                    self.assertFalse(
                        _other_process_can_exclusive_lock(ws_kanban),
                        "second kanban connect() released first connection's POSIX lock",
                    )
                    k1.execute("ROLLBACK")
                finally:
                    k1.close()

    def test_local_scratch_kanban_board_outside_governed_home_uses_native_handling(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]
            scratch_kanban = root / "local-scratch/kanban.db"
            scratch_kanban.parent.mkdir(parents=True)

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(root / "seed-home"),
                    "HERMES_MANAGED_DIR": "",
                    "CETIRUN_HERMES_NFS_HOME": "",
                    "PYTEST_CURRENT_TEST": "unmanaged-seed",
                    "HERMES_KANBAN_DB": str(scratch_kanban),
                }):
                    self._reset_caches()
                    sk_seed = kanban_connect_mod.connect()
                    try:
                        sk_seed.execute(
                            "INSERT INTO tasks (id, title, status, created_at) VALUES ('s-1', 'scratch', 'todo', 1700000003)"
                        )
                        sk_seed.commit()
                    finally:
                        sk_seed.close()
                self.assertEqual(scratch_kanban.read_bytes()[18], 2)
                kanban_connect_mod._INITIALIZED_PATHS.discard(str(scratch_kanban.resolve()))

                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(hermes_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
                    "HERMES_KANBAN_DB": str(scratch_kanban),
                }):
                    self._reset_caches()
                    # 1. Closed WAL board on local scratch stays WAL (not rewritten to DELETE).
                    sk_closed = kanban_connect_mod.connect()
                    try:
                        self.assertEqual(sk_closed.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                    finally:
                        sk_closed.close()
                    self.assertEqual(scratch_kanban.read_bytes()[18], 2)

                    # 2. Already-open healthy WAL board on local scratch is accepted (not refused).
                    sk_holder = sqlite3.connect(str(scratch_kanban), isolation_level=None)
                    try:
                        sk_holder.execute("BEGIN")
                        sk_holder.execute("SELECT COUNT(*) FROM tasks").fetchone()
                        kanban_connect_mod._INITIALIZED_PATHS.discard(str(scratch_kanban.resolve()))
                        sk_second = kanban_connect_mod.connect()
                        try:
                            rows = sk_second.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("s-1", "scratch")])
                        finally:
                            sk_second.close()
                        sk_holder.execute("COMMIT")
                    finally:
                        sk_holder.close()

    def test_optional_response_and_idempotency_stores_reach_memory_fallback_on_nfs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            state_wal_mod = modules["state_wal"]
            unopenable_dir = root / "unopenable-dir-as-db"
            unopenable_dir.mkdir()

            with mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                from gateway.platforms.api_server_response_store import ResponseStore
                from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore

                for vuln in (False, True):
                    with self.subTest(wal_reset_vulnerable=vuln), \
                            mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=vuln), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(home),
                                "HERMES_HOME": str(hermes_dir),
                                "HERMES_MANAGED_DIR": str(managed_dir),
                                "CETIRUN_HERMES_NFS_HOME": "true",
                            }):
                        self._reset_caches()
                        rs = ResponseStore(db_path=str(unopenable_dir))
                        try:
                            self.assertIsNone(rs._db_path)
                            rs.put("resp-1", {"ok": True})
                            self.assertEqual(rs.get("resp-1"), {"ok": True})
                        finally:
                            rs._conn.close()
                        idem = RunIdempotencyStore(db_path=str(unopenable_dir))
                        try:
                            self.assertFalse(idem.durable)
                            outcome, _ = idem.reserve("scope-a", "key-1", "fp-1", "run-1", {"status": "running"})
                            self.assertEqual(outcome, "created")
                        finally:
                            idem.close()

    def test_runtime_profile_import_rejects_orphan_sidecar_and_corrupt_wal_archives(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            profiles_mod = modules["profiles"]
            state_wal_mod = modules["state_wal"]

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "HERMES_HOME": str(hermes_dir),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }):
                # 1. Orphan WAL sidecar without state.db aborts before activation and preserves recovery file.
                orphan_stage = root / "orphan-export/orphan-disk"
                orphan_stage.mkdir(parents=True)
                (orphan_stage / "state.db-wal").write_bytes(b"orphan-wal-frame-data")
                orphan_archive = root / "orphan-profile.tar.gz"
                with tarfile.open(orphan_archive, "w:gz") as tar:
                    tar.add(orphan_stage, arcname="orphan-disk")
                self._reset_caches()
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    profiles_mod.import_profile(str(orphan_archive), name="rejected-orphan")
                self.assertFalse((hermes_dir / "profiles/rejected-orphan").exists())
                with tarfile.open(orphan_archive, "r:gz") as tar:
                    self.assertIn("orphan-disk/state.db-wal", tar.getnames())

                # 2. Corrupted WAL header archive aborts before activation.
                bad_stage = root / "bad-export/bad-disk"
                bad_stage.mkdir(parents=True)
                bad_header = bytearray(b"SQLite format 3\x00" + b"\x00" * 84)
                bad_header[18] = 2
                bad_header[19] = 2
                (bad_stage / "state.db").write_bytes(bytes(bad_header))
                bad_archive = root / "bad-profile.tar.gz"
                with tarfile.open(bad_archive, "w:gz") as tar:
                    tar.add(bad_stage, arcname="bad-disk")
                self._reset_caches()
                with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                    profiles_mod.import_profile(str(bad_archive), name="rejected-disk")
                self.assertFalse((hermes_dir / "profiles/rejected-disk").exists())

    def test_kanban_board_reached_via_scratch_directory_symlink_and_parent_traversal_converts_to_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]

            home_ws = home / "workspace"
            home_sub = home_ws / "sub"
            home_sub.mkdir(parents=True)
            scratch_dir = root / "local-scratch"
            scratch_dir.mkdir(parents=True)
            scratch_link = scratch_dir / "into-home-sub"
            scratch_link.symlink_to(home_sub)

            real_home_board = home_ws / "board.db"
            tricky_board_path = scratch_link / ".." / "board.db"

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                # Seed an existing WAL board on HOME while unmanaged.
                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(root / "seed-home"),
                    "HERMES_MANAGED_DIR": "",
                    "CETIRUN_HERMES_NFS_HOME": "",
                    "PYTEST_CURRENT_TEST": "unmanaged-seed",
                    "HERMES_KANBAN_DB": str(real_home_board),
                }):
                    self._reset_caches()
                    seed_conn = kanban_connect_mod.connect()
                    try:
                        seed_conn.execute(
                            "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-sym', 'via-link', 'todo', 1700000010)"
                        )
                        seed_conn.commit()
                    finally:
                        seed_conn.close()
                self.assertEqual(real_home_board.read_bytes()[18], 2)
                kanban_connect_mod._INITIALIZED_PATHS.discard(str(real_home_board.resolve()))

                # Reopen on NFS via scratch/into-home-sub/../board.db; must detect HOME mount and convert to DELETE.
                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(hermes_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
                    "HERMES_KANBAN_DB": str(tricky_board_path),
                }):
                    self._reset_caches()
                    conn = kanban_connect_mod.connect()
                    try:
                        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                        rows = conn.execute("SELECT id, title FROM tasks").fetchall()
                        self.assertEqual([(r[0], r[1]) for r in rows], [("k-sym", "via-link")])
                    finally:
                        conn.close()
                _assert_delete_on_disk(self, real_home_board)
                self.assertFalse((scratch_dir / "board.db").exists())

    def _prepare_unreadable_managed_fixture(self, root: Path):
        modules, home, hermes_dir, managed_dir = self._prepare_patched_native_env(root)
        unreadable_managed = root / "unreadable-managed"
        unreadable_managed.mkdir()
        (unreadable_managed / "config.yaml").write_text("database:\n  journal_mode: [unclosed\n", encoding="utf-8")
        home_real = os.path.realpath(home)
        ext4_mountinfo = root / "mountinfo-ext4"
        ext4_mountinfo.write_text("28 1 8:17 / / rw - ext4 /dev/root rw\n", encoding="utf-8")
        nfs_home_mountinfo = root / "mountinfo-nfs-home"
        nfs_home_mountinfo.write_text(
            f"28 1 8:17 / / rw - ext4 /dev/root rw\n"
            f"29 28 0:55 / {home_real} rw - nfs4 nfs.example:/exports/home rw\n",
            encoding="utf-8",
        )
        missing_mountinfo = str(root / "no-mountinfo")

        def make_wal_profile(name: str) -> Path:
            profile_dir = hermes_dir / "profiles" / name
            profile_dir.mkdir(parents=True)
            (profile_dir / "config.yaml").write_text(
                yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
            )
            return profile_dir

        return {
            "modules": modules,
            "home": home,
            "hermes_dir": hermes_dir,
            "managed_dir": managed_dir,
            "unreadable_managed": unreadable_managed,
            "ext4_mountinfo": str(ext4_mountinfo),
            "nfs_home_mountinfo": str(nfs_home_mountinfo),
            "missing_mountinfo": missing_mountinfo,
            "make_wal_profile": make_wal_profile,
        }

    def test_fresh_session_db_policy_under_unreadable_managed_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(self.hermes_state, "apply_wal_with_fallback", state_wal_mod.apply_wal_with_fallback), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                # 1. Verified NFS HOME (CETIRUN_HERMES_NFS_HOME=true) + unreadable managed config:
                #    brand-new SessionDB stays DELETE and retains sessions after restoring managed config.
                with self.subTest(mode="verified-nfs-home"):
                    nfs_profile = fx["make_wal_profile"]("nfs-session")
                    nfs_state_db = nfs_profile / "state.db"
                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(nfs_profile),
                        "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }):
                        self._reset_caches()
                        sdb = self.hermes_state.SessionDB(db_path=nfs_state_db)
                        try:
                            sdb.create_session("fresh-nfs-session", source="cli")
                            self.assertFalse(sdb._wal_active)
                        finally:
                            sdb.close()
                    _assert_delete_on_disk(self, nfs_state_db)

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(nfs_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }):
                        self._reset_caches()
                        sdb_reopened = self.hermes_state.SessionDB(db_path=nfs_state_db)
                        try:
                            self.assertFalse(sdb_reopened._wal_active)
                            self.assertIsNotNone(sdb_reopened.get_session("fresh-nfs-session"))
                        finally:
                            sdb_reopened.close()
                    _assert_delete_on_disk(self, nfs_state_db)

                # 2. Actual nfs4 mount without CETIRUN_HERMES_NFS_HOME + unreadable managed config:
                #    enforces DELETE on SessionDB and retains rows after restore.
                with self.subTest(mode="nfs4-mount-without-env"):
                    mount_profile = fx["make_wal_profile"]("mount-nfs-session")
                    mount_state_db = mount_profile / "state.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(mount_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                            }):
                        self._reset_caches()
                        mdb = self.hermes_state.SessionDB(db_path=mount_state_db)
                        try:
                            mdb.create_session("mount-nfs-session", source="cli")
                            self.assertFalse(mdb._wal_active)
                        finally:
                            mdb.close()
                    _assert_delete_on_disk(self, mount_state_db)

                # 3. Uncertain NFS boundary (unreadable mountinfo) + unreadable managed config:
                #    refuses opening SessionDB; restoring managed config creates clean DELETE DB and retains rows.
                with self.subTest(mode="uncertain-boundary-refusal"):
                    uncertain_profile = fx["make_wal_profile"]("uncertain-session")
                    uncertain_state_db = uncertain_profile / "state.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["missing_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(uncertain_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                            }):
                        self._reset_caches()
                        with self.assertRaisesRegex(
                            sqlite3.OperationalError, "cannot read managed SQLite journal_mode policy"
                        ):
                            self.hermes_state.SessionDB(db_path=uncertain_state_db)
                    self.assertFalse(uncertain_state_db.with_name("state.db-wal").exists())
                    self.assertFalse(uncertain_state_db.with_name("state.db-shm").exists())

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(uncertain_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "",
                    }):
                        self._reset_caches()
                        recovered = self.hermes_state.SessionDB(db_path=uncertain_state_db)
                        try:
                            recovered.create_session("after-restore-session", source="cli")
                            self.assertFalse(recovered._wal_active)
                            self.assertIsNotNone(recovered.get_session("after-restore-session"))
                        finally:
                            recovered.close()
                    _assert_delete_on_disk(self, uncertain_state_db)

                # 4. Disk-backed Agent (verified ext4 mount, no CETIRUN_HERMES_NFS_HOME) + unreadable managed config:
                #    preserves native handling so SessionDB keeps opening.
                with self.subTest(mode="disk-backed-native"):
                    disk_profile = fx["make_wal_profile"]("disk-session")
                    disk_state_db = disk_profile / "state.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["ext4_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(disk_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                            }):
                        self._reset_caches()
                        ddb = self.hermes_state.SessionDB(db_path=disk_state_db)
                        try:
                            ddb.create_session("disk-session-row", source="cli")
                            self.assertTrue(ddb._wal_active)
                            self.assertIsNotNone(ddb.get_session("disk-session-row"))
                        finally:
                            ddb.close()

    def test_fresh_plugin_db_policy_under_unreadable_managed_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            plugin_storage_mod = modules["plugin_storage"]
            state_wal_mod = modules["state_wal"]

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                # 1. Verified NFS HOME + unreadable managed config: brand-new plugin_db stays DELETE
                #    and retains rows after managed config is restored.
                with self.subTest(mode="verified-nfs-home"):
                    nfs_profile = fx["make_wal_profile"]("nfs-plugin")
                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(nfs_profile),
                        "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }):
                        self._reset_caches()
                        pdb = plugin_storage_mod.plugin_db("fresh-plugin")
                        try:
                            pdb.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                            pdb.execute("INSERT INTO kv VALUES ('k1', 'on-nfs')")
                            pdb.commit()
                        finally:
                            pdb.close()
                    nfs_plugin_db = nfs_profile / "plugin-data/fresh-plugin/data.db"
                    _assert_delete_on_disk(self, nfs_plugin_db)

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(nfs_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }):
                        self._reset_caches()
                        pdb_reopened = plugin_storage_mod.plugin_db("fresh-plugin")
                        try:
                            self.assertEqual(pdb_reopened.execute("SELECT k, v FROM kv").fetchall(), [("k1", "on-nfs")])
                        finally:
                            pdb_reopened.close()
                    _assert_delete_on_disk(self, nfs_plugin_db)

                # 2. Uncertain NFS boundary + unreadable managed config: refuses open;
                #    restoring managed config creates clean DELETE store and retains rows.
                with self.subTest(mode="uncertain-boundary-refusal"):
                    uncertain_profile = fx["make_wal_profile"]("uncertain-plugin")
                    uncertain_plugin_db = uncertain_profile / "plugin-data/refused-plugin/data.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["missing_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(uncertain_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                            }):
                        self._reset_caches()
                        with self.assertRaisesRegex(
                            sqlite3.OperationalError, "cannot read managed SQLite journal_mode policy"
                        ):
                            plugin_storage_mod.plugin_db("refused-plugin")
                    self.assertFalse(uncertain_plugin_db.with_name("data.db-wal").exists())
                    self.assertFalse(uncertain_plugin_db.with_name("data.db-shm").exists())

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(uncertain_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "",
                    }):
                        self._reset_caches()
                        pdb_recovered = plugin_storage_mod.plugin_db("refused-plugin")
                        try:
                            pdb_recovered.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                            pdb_recovered.execute("INSERT INTO kv VALUES ('k2', 'restored')")
                            pdb_recovered.commit()
                            self.assertEqual(
                                pdb_recovered.execute("SELECT k, v FROM kv").fetchall(), [("k2", "restored")]
                            )
                        finally:
                            pdb_recovered.close()
                    _assert_delete_on_disk(self, uncertain_plugin_db)

                # 3. Disk-backed Agent (verified ext4 mount) + unreadable managed config:
                #    preserves native handling so plugin_db keeps opening.
                with self.subTest(mode="disk-backed-native"):
                    disk_profile = fx["make_wal_profile"]("disk-plugin")
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["ext4_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(disk_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                            }):
                        self._reset_caches()
                        pdb_disk = plugin_storage_mod.plugin_db("disk-plugin")
                        try:
                            self.assertEqual(pdb_disk.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                            pdb_disk.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                            pdb_disk.execute("INSERT INTO kv VALUES ('k3', 'on-disk')")
                            pdb_disk.commit()
                            self.assertEqual(pdb_disk.execute("SELECT k, v FROM kv").fetchall(), [("k3", "on-disk")])
                        finally:
                            pdb_disk.close()

    def test_kanban_db_home_and_local_scratch_policy_under_unreadable_managed_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            kanban_connect_mod = modules["kanban_connect"]
            state_wal_mod = modules["state_wal"]

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                # 1. Verified NFS HOME + unreadable managed config: brand-new board on HOME stays DELETE
                #    and retains task rows after restoring managed config.
                with self.subTest(mode="verified-nfs-home"):
                    nfs_profile = fx["make_wal_profile"]("nfs-kanban")
                    nfs_board = nfs_profile / "workspace/kanban.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(nfs_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "true",
                                "HERMES_KANBAN_DB": str(nfs_board),
                            }):
                        self._reset_caches()
                        kdb = kanban_connect_mod.connect()
                        try:
                            kdb.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-nfs', 'on-nfs', 'todo', 1700000020)"
                            )
                            kdb.commit()
                        finally:
                            kdb.close()
                    _assert_delete_on_disk(self, nfs_board)

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(nfs_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(nfs_board),
                    }):
                        self._reset_caches()
                        kdb_reopened = kanban_connect_mod.connect()
                        try:
                            rows = kdb_reopened.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("k-nfs", "on-nfs")])
                        finally:
                            kdb_reopened.close()
                    _assert_delete_on_disk(self, nfs_board)

                # 2. Verified NFS HOME + unreadable managed config + healthy WAL Kanban board on local scratch
                #    (verified off governed volume): reopening succeeds natively and preserves WAL & rows.
                with self.subTest(mode="local-scratch-off-governed-volume"):
                    scratch_board = root / "local-scratch/kanban.db"
                    scratch_board.parent.mkdir(parents=True)
                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(root / "seed-home"),
                        "HERMES_MANAGED_DIR": "",
                        "CETIRUN_HERMES_NFS_HOME": "",
                        "PYTEST_CURRENT_TEST": "unmanaged-seed",
                        "HERMES_KANBAN_DB": str(scratch_board),
                    }):
                        self._reset_caches()
                        seed = kanban_connect_mod.connect()
                        try:
                            seed.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-scr-1', 'scratch-init', 'todo', 1700000021)"
                            )
                            seed.commit()
                        finally:
                            seed.close()
                    self.assertEqual(scratch_board.read_bytes()[18], 2)
                    kanban_connect_mod._INITIALIZED_PATHS.discard(str(scratch_board.resolve()))

                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(fx["hermes_dir"]),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "true",
                                "HERMES_KANBAN_DB": str(scratch_board),
                            }):
                        self._reset_caches()
                        kdb_scratch = kanban_connect_mod.connect()
                        try:
                            self.assertEqual(kdb_scratch.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                            kdb_scratch.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-scr-2', 'scratch-next', 'todo', 1700000022)"
                            )
                            kdb_scratch.commit()
                            rows = kdb_scratch.execute("SELECT id, title FROM tasks ORDER BY id").fetchall()
                            self.assertEqual(
                                [(r[0], r[1]) for r in rows],
                                [("k-scr-1", "scratch-init"), ("k-scr-2", "scratch-next")],
                            )
                        finally:
                            kdb_scratch.close()
                    self.assertEqual(scratch_board.read_bytes()[18], 2)

                # 3. Uncertain NFS boundary + unreadable managed config: refuses open;
                #    restoring managed config creates clean DELETE board and retains rows.
                with self.subTest(mode="uncertain-boundary-refusal"):
                    uncertain_profile = fx["make_wal_profile"]("uncertain-kanban")
                    uncertain_board = uncertain_profile / "workspace/kanban.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["missing_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(uncertain_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                                "HERMES_KANBAN_DB": str(uncertain_board),
                            }):
                        self._reset_caches()
                        with self.assertRaisesRegex(
                            sqlite3.OperationalError, "cannot read managed SQLite journal_mode policy"
                        ):
                            kanban_connect_mod.connect()
                    self.assertFalse(uncertain_board.with_name("kanban.db-wal").exists())
                    self.assertFalse(uncertain_board.with_name("kanban.db-shm").exists())

                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(uncertain_profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "",
                        "HERMES_KANBAN_DB": str(uncertain_board),
                    }):
                        self._reset_caches()
                        kdb_restored = kanban_connect_mod.connect()
                        try:
                            kdb_restored.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-res', 'restored', 'todo', 1700000023)"
                            )
                            kdb_restored.commit()
                            rows = kdb_restored.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("k-res", "restored")])
                        finally:
                            kdb_restored.close()
                    _assert_delete_on_disk(self, uncertain_board)

                # 4. Disk-backed Agent (verified ext4 mount) + unreadable managed config:
                #    preserves native handling so Kanban board keeps opening.
                with self.subTest(mode="disk-backed-native"):
                    disk_profile = fx["make_wal_profile"]("disk-kanban")
                    disk_board = disk_profile / "workspace/kanban.db"
                    with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["ext4_mountinfo"]), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(disk_profile),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": "",
                                "HERMES_KANBAN_DB": str(disk_board),
                            }):
                        self._reset_caches()
                        kdb_disk = kanban_connect_mod.connect()
                        try:
                            self.assertEqual(kdb_disk.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                            kdb_disk.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-dsk', 'on-disk', 'todo', 1700000024)"
                            )
                            kdb_disk.commit()
                            rows = kdb_disk.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("k-dsk", "on-disk")])
                        finally:
                            kdb_disk.close()

    def test_memory_fallback_stores_keep_working_under_unreadable_managed_config(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            unopenable_dir = root / "unopenable-dir-as-db"
            unopenable_dir.mkdir()

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)):
                from gateway.platforms.api_server_response_store import ResponseStore
                from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore

                cases = (
                    ("nfs-home-unreadable-managed", "true", fx["nfs_home_mountinfo"]),
                    ("uncertain-boundary-unreadable-managed", "", fx["missing_mountinfo"]),
                )
                for label, nfs_flag, mountinfo in cases:
                    with self.subTest(case=label), \
                            mock.patch.object(compat_mod, "_MOUNTINFO_PATH", mountinfo), \
                            mock.patch.dict(os.environ, {
                                "HOME": str(fx["home"]),
                                "HERMES_HOME": str(fx["hermes_dir"]),
                                "HERMES_MANAGED_DIR": str(fx["unreadable_managed"]),
                                "CETIRUN_HERMES_NFS_HOME": nfs_flag,
                            }):
                        self._reset_caches()
                        rs = ResponseStore(db_path=str(unopenable_dir))
                        try:
                            self.assertIsNone(rs._db_path)
                            rs.put(f"resp-{label}", {"ok": True})
                            self.assertEqual(rs.get(f"resp-{label}"), {"ok": True})
                        finally:
                            rs._conn.close()
                        idem = RunIdempotencyStore(db_path=str(unopenable_dir))
                        try:
                            self.assertFalse(idem.durable)
                            outcome, _ = idem.reserve(
                                f"scope-{label}", "key-1", "fp-1", "run-1", {"status": "running"}
                            )
                            self.assertEqual(outcome, "created")
                        finally:
                            idem.close()

    def test_ondemand_plugin_and_kanban_stores_recover_stale_shm_and_respect_active_readers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            plugin_storage_mod = modules["plugin_storage"]
            kanban_connect_mod = modules["kanban_connect"]

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]):
                # 1. Plugin DB on demand: DELETE + stale regular -shm fails closed while reader active,
                #    then recovers cleanly once reader finishes.
                with self.subTest(store="plugin-db"):
                    profile = fx["make_wal_profile"]("plugin-stale-shm")
                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        pdb = plugin_storage_mod.plugin_db("stale-shm-plugin")
                        try:
                            pdb.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                            pdb.execute("INSERT INTO kv VALUES ('k1', 'before-stale-shm')")
                            pdb.commit()
                        finally:
                            pdb.close()
                        plugin_db_path = profile / "plugin-data/stale-shm-plugin/data.db"
                        _assert_delete_on_disk(self, plugin_db_path)
                        plugin_shm = _seed_real_stale_shm(plugin_db_path)

                        # Active reader blocks cleanup and preserves -shm.
                        reader = sqlite3.connect(str(plugin_db_path), isolation_level=None)
                        try:
                            reader.execute("BEGIN")
                            reader.execute("SELECT k, v FROM kv").fetchall()
                            with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                                plugin_storage_mod.plugin_db("stale-shm-plugin")
                            self.assertTrue(plugin_shm.exists())
                        finally:
                            reader.execute("COMMIT")
                            reader.close()

                        # Once quiesced, plugin_db recovers automatically under exclusive lock.
                        recovered = plugin_storage_mod.plugin_db("stale-shm-plugin")
                        try:
                            self.assertEqual(recovered.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            self.assertEqual(recovered.execute("SELECT k, v FROM kv").fetchall(), [("k1", "before-stale-shm")])
                        finally:
                            recovered.close()
                        _assert_delete_on_disk(self, plugin_db_path)

                # 2. Workspace Kanban board on demand (including already-initialized path):
                #    DELETE + stale regular -shm fails closed while reader active, then recovers cleanly.
                with self.subTest(store="kanban-board"):
                    profile = fx["make_wal_profile"]("kanban-stale-shm")
                    board_path = profile / "workspace/kanban.db"
                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(board_path),
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        kdb = kanban_connect_mod.connect()
                        try:
                            kdb.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-shm', 'keep-me', 'todo', 1700000030)"
                            )
                            kdb.commit()
                        finally:
                            kdb.close()
                        _assert_delete_on_disk(self, board_path)
                        board_shm = _seed_real_stale_shm(board_path)

                        # Active reader blocks cleanup and preserves -shm even on repeat open.
                        reader = sqlite3.connect(str(board_path), isolation_level=None)
                        try:
                            reader.execute("BEGIN")
                            reader.execute("SELECT id, title FROM tasks").fetchall()
                            with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                                kanban_connect_mod.connect()
                            self.assertTrue(board_shm.exists())
                        finally:
                            reader.execute("COMMIT")
                            reader.close()

                        # Once quiesced, repeat connect() bypasses fast-path cache and cleans stale -shm.
                        recovered_kdb = kanban_connect_mod.connect()
                        try:
                            self.assertEqual(recovered_kdb.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            rows = recovered_kdb.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("k-shm", "keep-me")])
                        finally:
                            recovered_kdb.close()
                        _assert_delete_on_disk(self, board_path)

    def test_external_board_under_nfs_home_refuses_unknown_mount_and_keeps_verified_local_native(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            kanban_connect_mod = modules["kanban_connect"]

            external_board = root / "external-mount/kanban.db"
            _seed_wal_db(external_board, "external-wal")
            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(fx["hermes_dir"]),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
                "HERMES_KANBAN_DB": str(external_board),
            }

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.dict(os.environ, env):
                # 1. Unreadable mountinfo on an external board refuses the open fail-closed
                #    instead of treating an unknown mount (potentially a second NFS mount) as local.
                with self.subTest(mount="unknown-mountinfo"), \
                        mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["missing_mountinfo"]):
                    self._reset_caches()
                    with self.assertRaisesRegex(ValueError, "cannot verify filesystem mount type"):
                        kanban_connect_mod.connect()
                    self.assertEqual(external_board.read_bytes()[18], 2)

                # 2. Verified local board (ext4 mountinfo) keeps native handling.
                with self.subTest(mount="verified-local"), \
                        mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["ext4_mountinfo"]):
                    self._reset_caches()
                    kdb_local = kanban_connect_mod.connect()
                    try:
                        self.assertEqual(kdb_local.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
                        kdb_local.execute(
                            "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-ext', 'local-ok', 'todo', 1700000031)"
                        )
                        kdb_local.commit()
                        rows = kdb_local.execute("SELECT id, title FROM tasks").fetchall()
                        self.assertEqual([(r[0], r[1]) for r in rows], [("k-ext", "local-ok")])
                    finally:
                        kdb_local.close()

    def test_plugin_db_preserves_sibling_sqlite_database_named_like_shm_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            plugin_storage_mod = modules["plugin_storage"]

            profile = fx["make_wal_profile"]("plugin-sibling-db")
            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(profile),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
            }
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                    mock.patch.dict(os.environ, env):
                self._reset_caches()
                # 1. plugin_db() rejects reserved SQLite sidecar suffixes (-journal, -wal, -shm)
                #    in both directions (before AND after opening data.db).
                for bad_name in ("data.db-journal", "data.db-wal", "data.db-shm"):
                    with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                        plugin_storage_mod.plugin_db("multi-store", bad_name)

                primary = plugin_storage_mod.plugin_db("multi-store", "data.db")
                try:
                    primary.execute("CREATE TABLE primary_t (v TEXT)")
                    primary.execute("INSERT INTO primary_t VALUES ('p1')")
                    primary.commit()
                finally:
                    primary.close()

                for bad_name in ("data.db-journal", "data.db-wal", "data.db-shm"):
                    with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                        plugin_storage_mod.plugin_db("multi-store", bad_name)

                # 2. If a pre-existing sibling SQLite DB sits on disk at data.db-shm or data.db-journal
                #    (e.g., created externally before this guard), reopening data.db refuses fail-closed
                #    and preserves the sibling database's committed rows intact.
                for suffix in ("-shm", "-journal"):
                    with self.subTest(suffix=suffix):
                        store_name = f"preexisting{suffix}"
                        p = plugin_storage_mod.plugin_db(store_name, "data.db")
                        try:
                            p.execute("CREATE TABLE primary_t (v TEXT)")
                            p.execute("INSERT INTO primary_t VALUES ('p1')")
                            p.commit()
                        finally:
                            p.close()
                        sibling_path = profile / f"plugin-data/{store_name}/data.db{suffix}"
                        sib = sqlite3.connect(str(sibling_path))
                        try:
                            sib.execute("CREATE TABLE sibling_t (id INTEGER PRIMARY KEY, payload TEXT)")
                            for idx in range(70):
                                sib.execute("INSERT INTO sibling_t VALUES (?, ?)", (idx, f"committed-{idx}-" + ("z" * 400)))
                            sib.commit()
                        finally:
                            sib.close()
                        self.assertGreaterEqual(sibling_path.stat().st_size, 32768)

                        with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                            plugin_storage_mod.plugin_db(store_name, "data.db")

                        self.assertTrue(sibling_path.exists())
                        check = sqlite3.connect(str(sibling_path))
                        try:
                            self.assertEqual(check.execute("SELECT COUNT(*) FROM sibling_t").fetchone()[0], 70)
                            self.assertTrue(
                                check.execute("SELECT payload FROM sibling_t WHERE id = 0").fetchone()[0].startswith("committed-0-")
                            )
                        finally:
                            check.close()

    def test_plugin_db_preserves_live_sibling_transaction_locks_and_retained_wal_siblings(self):
        import hermes_cli.sqlite_safe_read as safe_read

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            plugin_storage_mod = modules["plugin_storage"]

            profile = fx["make_wal_profile"]("plugin-live-locks")
            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(profile),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
            }
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                    mock.patch.dict(os.environ, env):
                self._reset_caches()

                # 0. open_db() used by plugin_db() registers in sqlite_safe_read while open and untracks on close.
                with self.subTest(case="plugin-db-connect-tracked"):
                    tracked_path = profile / "plugin-data/tracked-plugin/data.db"
                    self.assertFalse(safe_read.has_live_connection(tracked_path))
                    conn = plugin_storage_mod.plugin_db("tracked-plugin", "data.db")
                    try:
                        self.assertTrue(safe_read.has_live_connection(tracked_path))
                    finally:
                        conn.close()
                    self.assertFalse(safe_read.has_live_connection(tracked_path))

                # 1. Pre-existing open sibling DB at data.db-shm / data.db-journal with an active EXCLUSIVE
                #    transaction: reopening data.db must refuse without releasing its POSIX lock.
                for suffix in ("-shm", "-journal"):
                    with self.subTest(case=f"open-sibling{suffix}-lock-preserved"):
                        store_name = f"locked-store{suffix}"
                        primary = plugin_storage_mod.plugin_db(store_name, "data.db")
                        try:
                            primary.execute("CREATE TABLE p (v TEXT)")
                            primary.commit()
                        finally:
                            primary.close()

                        sibling_path = profile / f"plugin-data/{store_name}/data.db{suffix}"
                        sibling = sqlite3.connect(str(sibling_path), isolation_level=None)
                        try:
                            sibling.execute("CREATE TABLE s (id INTEGER PRIMARY KEY, body TEXT)")
                            idx = 0
                            while sibling_path.stat().st_size < 32768 or sibling_path.stat().st_size % 32768 != 0:
                                sibling.execute("INSERT INTO s VALUES (?, ?)", (idx, f"row-{idx}-" + ("m" * 450)))
                                idx += 1
                            sibling.execute("BEGIN EXCLUSIVE")
                            sibling.execute("INSERT INTO s VALUES (99999, 'active-exclusive-row')")
                            if sys.platform == "linux":
                                self.assertFalse(_other_process_can_exclusive_lock(sibling_path))
                            with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                                plugin_storage_mod.plugin_db(store_name, "data.db")
                            if sys.platform == "linux":
                                self.assertFalse(_other_process_can_exclusive_lock(sibling_path))
                            sibling.execute("COMMIT")
                        finally:
                            sibling.close()

                        check = sqlite3.connect(str(sibling_path))
                        try:
                            self.assertEqual(
                                check.execute("SELECT body FROM s WHERE id = 99999").fetchone(),
                                ("active-exclusive-row",),
                            )
                        finally:
                            check.close()

                # 2. Retained WAL primary plugin DB + closed pre-existing sibling SQLite DBs at -shm, -wal, -journal:
                #    plugin_db(store_name, "data.db") refuses BEFORE SQLite modifies or deletes any of them.
                for suffix in ("-shm", "-wal", "-journal"):
                    with self.subTest(case=f"retained-wal-sibling{suffix}"):
                        store_name = f"wal-store{suffix}"
                        store_dir = profile / "plugin-data" / store_name
                        primary_path = store_dir / "data.db"
                        _seed_wal_db(primary_path, "retained-wal-primary")
                        sibling_path = store_dir / f"data.db{suffix}"
                        sib = sqlite3.connect(str(sibling_path))
                        try:
                            sib.execute("CREATE TABLE keep (id INTEGER PRIMARY KEY, body TEXT)")
                            for idx in range(70):
                                sib.execute("INSERT INTO keep VALUES (?, ?)", (idx, f"keep-{idx}-" + ("k" * 400)))
                            sib.commit()
                        finally:
                            sib.close()
                        before_bytes = sibling_path.read_bytes()

                        with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                            plugin_storage_mod.plugin_db(store_name, "data.db")

                        self.assertEqual(primary_path.read_bytes()[18], 2)
                        self.assertEqual(sibling_path.read_bytes(), before_bytes)

    def test_live_kanban_recovery_and_readback_use_sqlite_safe_read_tracking(self):
        import hermes_cli.sqlite_safe_read as safe_read

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            kanban_connect_mod = modules["kanban_connect"]

            profile = fx["make_wal_profile"]("kanban-tracked-recovery")
            board_path = profile / "workspace/kanban.db"
            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(profile),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
                "HERMES_KANBAN_DB": str(board_path),
            }
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                    mock.patch.dict(os.environ, env):
                self._reset_caches()
                kdb = kanban_connect_mod.connect()
                try:
                    kdb.execute(
                    "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-trk', 'tracked', 'todo', 1700000032)"
                    )
                    kdb.commit()
                finally:
                    kdb.close()
                _assert_delete_on_disk(self, board_path)
                _seed_real_stale_shm(board_path)
                self.assertFalse(safe_read.has_live_connection(board_path))

                observed: dict[str, object] = {}
                real_unlink = compat_mod._unlink_stale_shm_under_exclusive_lock
                real_connect_live = compat_mod._connect_live_sqlite

                def spy_unlink(display_root, path, conn, *args, **kwargs):
                    # During live cleanup under BEGIN EXCLUSIVE, the connection must be tracked in
                    # sqlite_safe_read so concurrent raw header probes skip open()/close() and
                    # cannot cancel our POSIX exclusive lock on Linux.
                    observed["cleanup_tracked"] = safe_read.has_live_connection(path)
                    observed["cleanup_preopen_refused"] = safe_read.read_header_bytes_preopen(path, length=64) is None
                    kanban_connect_mod._validate_sqlite_header(path)
                    observed["cleanup_lock_survived_header_probe"] = not _other_process_can_exclusive_lock(path)
                    try:
                        with safe_read.offline_file_access(path, what="test"):
                            observed["cleanup_offline_blocked"] = False
                    except safe_read.LiveConnectionError:
                        observed["cleanup_offline_blocked"] = True
                    return real_unlink(display_root, path, conn, *args, **kwargs)

                def spy_connect_live(target, *, tracking_path, **kwargs):
                    conn = real_connect_live(target, tracking_path=tracking_path, **kwargs)
                    if isinstance(target, str) and "mode=ro" in target:
                        observed["readback_tracked"] = safe_read.has_live_connection(tracking_path)
                        observed["readback_preopen_refused"] = (
                            safe_read.read_header_bytes_preopen(tracking_path, length=64) is None
                        )
                    return conn

                with mock.patch.object(compat_mod, "_unlink_stale_shm_under_exclusive_lock", side_effect=spy_unlink), \
                        mock.patch.object(compat_mod, "_connect_live_sqlite", side_effect=spy_connect_live):
                    recovered = kanban_connect_mod.connect()
                    try:
                        self.assertTrue(safe_read.has_live_connection(board_path))
                        rows = recovered.execute("SELECT id, title FROM tasks").fetchall()
                        self.assertEqual([(r[0], r[1]) for r in rows], [("k-trk", "tracked")])
                    finally:
                        recovered.close()

                self.assertEqual(
                    observed,
                    {
                        "cleanup_tracked": True,
                        "cleanup_preopen_refused": True,
                        "cleanup_lock_survived_header_probe": True,
                        "cleanup_offline_blocked": True,
                        "readback_tracked": True,
                        "readback_preopen_refused": True,
                    },
                )
                # After connect() closes, no leaked tracking entry remains and preopen reads work again.
                self.assertFalse(safe_read.has_live_connection(board_path))
                self.assertTrue(
                    (safe_read.read_header_bytes_preopen(board_path, length=16) or b"").startswith(b"SQLite format 3\x00")
                )
                _assert_delete_on_disk(self, board_path)

    def test_plugin_and_kanban_recover_interrupted_shm_and_ambiguous_errors_avoid_inplace_advice(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_wal_mod = modules["state_wal"]
            plugin_storage_mod = modules["plugin_storage"]
            kanban_connect_mod = modules["kanban_connect"]

            profile = fx["make_wal_profile"]("interrupted-shm-native")

            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]):
                # 1. Plugin DB with crashed genuine -wal + interrupted 4096-byte all-zero -shm recovers cleanly.
                with self.subTest(store="plugin-db-interrupted-4k-zero-shm"):
                    src_dir = root / "plug-snap"
                    src_dir.mkdir()
                    src_db = src_dir / "data.db"
                    w = sqlite3.connect(str(src_db), isolation_level=None)
                    try:
                        w.execute("PRAGMA journal_mode=WAL")
                        w.execute("PRAGMA wal_autocheckpoint=0")
                        w.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                        w.execute("INSERT INTO kv VALUES ('k-int', 'from-crashed-wal')")
                        plug_db_bytes = src_db.read_bytes()
                        plug_wal_bytes = (src_dir / "data.db-wal").read_bytes()
                        pdir = profile / "plugin-data/interrupted-plugin"
                        pdir.mkdir(parents=True, exist_ok=True)
                        (pdir / "data.db").write_bytes(plug_db_bytes)
                        (pdir / "data.db-wal").write_bytes(plug_wal_bytes)
                        (pdir / "data.db-shm").write_bytes(b"\x00" * 4096)
                    finally:
                        w.close()

                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        pdb = plugin_storage_mod.plugin_db("interrupted-plugin", "data.db")
                        try:
                            self.assertEqual(pdb.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            self.assertEqual(pdb.execute("SELECT k, v FROM kv").fetchall(), [("k-int", "from-crashed-wal")])
                        finally:
                            pdb.close()
                    _assert_delete_on_disk(self, profile / "plugin-data/interrupted-plugin/data.db")

                # 2. Kanban board with crashed genuine -wal + interrupted 0-byte -shm recovers cleanly.
                with self.subTest(store="kanban-interrupted-0b-shm"):
                    board_path = profile / "workspace/interrupted-kanban.db"
                    board_path.parent.mkdir(parents=True, exist_ok=True)
                    src_dir = root / "kb-snap"
                    src_dir.mkdir()
                    src_kb = src_dir / "kanban.db"
                    with mock.patch.dict(os.environ, {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(root / "seed-kb"),
                        "HERMES_MANAGED_DIR": "",
                        "CETIRUN_HERMES_NFS_HOME": "",
                        "PYTEST_CURRENT_TEST": "seed",
                        "HERMES_KANBAN_DB": str(src_kb),
                    }):
                        self._reset_caches()
                        seed = kanban_connect_mod.connect()
                        try:
                            seed.isolation_level = None
                            seed.execute("PRAGMA wal_autocheckpoint=0")
                            seed.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('k-int', 'rebuilt', 'todo', 1700000040)"
                            )
                            board_path.write_bytes(src_kb.read_bytes())
                            board_path.with_name(board_path.name + "-wal").write_bytes(
                                (src_dir / "kanban.db-wal").read_bytes()
                            )
                            board_path.with_name(board_path.name + "-shm").write_bytes(b"")
                        finally:
                            seed.close()

                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(board_path),
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        kdb = kanban_connect_mod.connect()
                        try:
                            self.assertEqual(kdb.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            rows = kdb.execute("SELECT id, title FROM tasks").fetchall()
                            self.assertEqual([(r[0], r[1]) for r in rows], [("k-int", "rebuilt")])
                        finally:
                            kdb.close()
                    _assert_delete_on_disk(self, board_path)

                # 3. Short non-zero sibling SQLite DB at data.db-shm beside WAL primary + genuine -wal:
                #    plugin_db refuses BEFORE SQLite opens primary, preserves sibling DB intact, and
                #    error guidance avoids recommending in-place sqlite3 conversion.
                with self.subTest(store="plugin-short-sibling-safe-guidance"):
                    pdir = profile / "plugin-data/short-sibling-plugin"
                    pdir.mkdir(parents=True, exist_ok=True)
                    primary_path = pdir / "data.db"
                    sib_path = pdir / "data.db-shm"
                    primary_path.write_bytes(plug_db_bytes)
                    primary_path.with_name("data.db-wal").write_bytes(plug_wal_bytes)
                    sib = sqlite3.connect(str(sib_path), isolation_level=None)
                    try:
                        sib.execute("CREATE TABLE keep (v TEXT)")
                        sib.execute("INSERT INTO keep VALUES ('do-not-destroy')")
                    finally:
                        sib.close()
                    before_sib = sib_path.read_bytes()
                    self.assertLess(len(before_sib), 32768)

                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        with self.assertRaises(ValueError) as ctx:
                            plugin_storage_mod.plugin_db("short-sibling-plugin", "data.db")
                    msg = str(ctx.exception)
                    self.assertIn("preserve", msg)
                    self.assertIn("establish which store owns each file before opening any of them writable", msg)
                    self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                    self.assertNotIn("journal_mode=DELETE", msg)
                    self.assertEqual(sib_path.read_bytes(), before_sib)

                # 4. Native plugin_db recovers SQLite reattachment 3-byte iVersion prefix AND populated
                #    frame-map with zeroed WalIndexHdr from an intact crashed WAL.
                for label, mutate_shm in (
                    ("reattach-3b-version-prefix", lambda raw: struct.pack("=I", 3007000)[:3]),
                    ("framemap-zero-headers", lambda raw: (b"\x00" * 96) + raw[96:]),
                ):
                    with self.subTest(store=f"plugin-native-{label}"):
                        src_dir = root / f"plug-nat-{label}"
                        src_dir.mkdir()
                        src_db = src_dir / "data.db"
                        w = sqlite3.connect(str(src_db), isolation_level=None)
                        try:
                            w.execute("PRAGMA journal_mode=WAL")
                            w.execute("PRAGMA wal_autocheckpoint=0")
                            w.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                            w.execute("INSERT INTO kv VALUES ('k-nat', ?)", (label,))
                            pdir = profile / f"plugin-data/native-{label}"
                            pdir.mkdir(parents=True, exist_ok=True)
                            (pdir / "data.db").write_bytes(src_db.read_bytes())
                            (pdir / "data.db-wal").write_bytes((src_dir / "data.db-wal").read_bytes())
                            (pdir / "data.db-shm").write_bytes(mutate_shm((src_dir / "data.db-shm").read_bytes()))
                        finally:
                            w.close()

                        env = {
                            "HOME": str(fx["home"]),
                            "HERMES_HOME": str(profile),
                            "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                            "CETIRUN_HERMES_NFS_HOME": "true",
                        }
                        with mock.patch.dict(os.environ, env):
                            self._reset_caches()
                            pdb = plugin_storage_mod.plugin_db(f"native-{label}", "data.db")
                            try:
                                self.assertEqual(pdb.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                                self.assertEqual(pdb.execute("SELECT k, v FROM kv").fetchall(), [("k-nat", label)])
                            finally:
                                pdb.close()
                        _assert_delete_on_disk(self, profile / f"plugin-data/native-{label}/data.db")

                # 5. Native Kanban board rejects companion suffixes (-journal/-wal/-shm) on connect/init/repair,
                #    recovers empty 0-byte primary + genuine initial rollback journal, and detects/converts
                #    cached WAL boards with complete -shm or no -shm without opening SQLite in normal mode.
                with self.subTest(store="kanban-companion-names-empty-journal-and-shm-free-probe"):
                    kdir = profile / "workspace/kanban-round6"
                    kdir.mkdir(parents=True, exist_ok=True)
                    env = {
                        "HOME": str(fx["home"]),
                        "HERMES_HOME": str(profile),
                        "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                    }
                    with mock.patch.dict(os.environ, env):
                        self._reset_caches()
                        for bad_name in ("board.db-journal", "board.db-wal", "board.db-shm"):
                            bad_path = kdir / bad_name
                            with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                                kanban_connect_mod.connect(db_path=bad_path)
                            with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                                kanban_connect_mod.init_db(db_path=bad_path)
                            with self.assertRaisesRegex(ValueError, "reserved SQLite sidecar suffix"):
                                kanban_connect_mod.repair_db(db_path=bad_path)

                        # Empty 0-byte primary + genuine initial rollback journal recovers cleanly on connect().
                        seed_e = root / "native-empty-seed.db"
                        ce = sqlite3.connect(str(seed_e), isolation_level=None)
                        try:
                            ce.execute("PRAGMA journal_mode=DELETE")
                            ce.execute("PRAGMA cache_size=2")
                            ce.execute("BEGIN EXCLUSIVE")
                            ce.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
                            for i in range(40):
                                ce.execute("INSERT INTO t VALUES (?, ?)", (i, "x" * 2000))
                            spilled_primary = seed_e.read_bytes()
                            init_j = seed_e.with_name(seed_e.name + "-journal").read_bytes()
                            ce.execute("ROLLBACK")
                        finally:
                            ce.close()
                        self.assertGreater(len(spilled_primary), 4096)
                        self.assertEqual(spilled_primary[:4096], b"\x00" * 4096)
                        empty_board = kdir / "empty-hot-board.db"
                        empty_board.write_bytes(b"")
                        empty_board.with_name(empty_board.name + "-journal").write_bytes(init_j)
                        kempty = kanban_connect_mod.connect(db_path=empty_board)
                        try:
                            self.assertEqual(kempty.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                        finally:
                            kempty.close()
                        _assert_delete_on_disk(self, empty_board)

                        # Keep the actual spilled non-empty zero-header primary DB paired with its
                        # synced init_db_size=0 hot journal and verify BOTH connect() and repair_db()
                        # roll it back under lock without misclassifying it as corrupt.
                        spilled_board = kdir / "spilled-hot-board.db"
                        spilled_board.write_bytes(spilled_primary)
                        spilled_board.with_name(spilled_board.name + "-journal").write_bytes(init_j)
                        kspilled = kanban_connect_mod.connect(db_path=spilled_board)
                        try:
                            self.assertEqual(kspilled.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            kspilled.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('sp1', 'recovered', 'todo', 1700000098)"
                            )
                            kspilled.commit()
                        finally:
                            kspilled.close()
                        self.assertEqual(list(kdir.glob("spilled-hot-board.db*.corrupt*")), [])
                        _assert_delete_on_disk(self, spilled_board)

                        spilled_rep = kdir / "spilled-repair-board.db"
                        spilled_rep.write_bytes(spilled_primary)
                        spilled_rep.with_name(spilled_rep.name + "-journal").write_bytes(init_j)
                        self.assertEqual(kanban_connect_mod.repair_db(db_path=spilled_rep).status, "ok")
                        self.assertEqual(spilled_rep.stat().st_size, 0)
                        self.assertFalse(spilled_rep.with_name(spilled_rep.name + "-journal").exists())
                        self.assertEqual(list(kdir.glob("spilled-repair-board.db*.corrupt*")), [])

                        # Cached Kanban board externally replaced with WAL + complete -shm:
                        # is_wal_store_for_nfs detects WAL without opening SQLite/-shm, then connect()
                        # converts via WAL-without-shm back to DELETE.
                        cached_board = kdir / "cached-shm-free.db"
                        k1 = kanban_connect_mod.connect(db_path=cached_board)
                        try:
                            k1.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('t1', 'before', 'todo', 1700000099)"
                            )
                            k1.commit()
                        finally:
                            k1.close()
                        self.assertIn(str(cached_board.resolve()), kanban_connect_mod._INITIALIZED_PATHS)

                        # Externally switch cached board to WAL with a complete -shm + uncheckpointed frame.
                        ext = sqlite3.connect(str(cached_board), isolation_level=None)
                        try:
                            ext.execute("PRAGMA journal_mode=WAL")
                            ext.execute("PRAGMA wal_autocheckpoint=0")
                            ext.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('t2', 'wal-frame', 'todo', 1700000100)"
                            )
                            wb = cached_board.with_name(cached_board.name + "-wal").read_bytes()
                            sb = cached_board.with_name(cached_board.name + "-shm").read_bytes()
                        finally:
                            ext.close()
                        cached_board.with_name(cached_board.name + "-wal").write_bytes(wb)
                        cached_board.with_name(cached_board.name + "-shm").write_bytes(sb)

                        with mock.patch.object(
                            compat_mod.sqlite3,
                            "connect",
                            side_effect=AssertionError("cached probe must not open sqlite/-shm"),
                        ):
                            self.assertTrue(compat_mod.is_wal_store_for_nfs(cached_board))

                        k2 = kanban_connect_mod.connect(db_path=cached_board)
                        try:
                            self.assertEqual(k2.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                            ids = [r[0] for r in k2.execute("SELECT id FROM tasks ORDER BY id").fetchall()]
                            self.assertEqual(ids, ["t1", "t2"])
                        finally:
                            k2.close()
                        _assert_delete_on_disk(self, cached_board)

                        # 6. repair_db() validates companions under _cross_process_init_lock BEFORE
                        #    _probe_for_corruption opens SQLite writable or takes any backup.
                        rep_board = kdir / "repair-guard.db"
                        kr = kanban_connect_mod.connect(db_path=rep_board)
                        try:
                            kr.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('r1', 'keep', 'todo', 1700000101)"
                            )
                            kr.commit()
                        finally:
                            kr.close()
                        # Unrelated workspace file AND sibling SQLite DB at <board>-journal must survive untouched.
                        for label, payload in (
                            ("unrelated-text", b"do-not-delete-my-workspace-file"),
                            ("zero-prefixed-28", (b"\x00" * 28) + b"unrelated-binary-data"),
                        ):
                            rep_j = rep_board.with_name(rep_board.name + "-journal")
                            rep_j.write_bytes(payload)
                            try:
                                with self.assertRaises(ValueError) as ctx:
                                    kanban_connect_mod.repair_db(db_path=rep_board)
                                msg = str(ctx.exception)
                                self.assertIn("preserve", msg)
                                self.assertNotIn("wal_checkpoint(TRUNCATE)", msg)
                                self.assertTrue(rep_j.exists(), f"repair_db removed {label} at -journal")
                                self.assertEqual(rep_j.read_bytes(), payload)
                                self.assertEqual(list(kdir.glob("repair-guard.db*.corrupt*")), [])
                            finally:
                                rep_j.unlink(missing_ok=True)

                        # Sibling SQLite DB at <board>-journal on a local non-NFS board is also preserved by repair_db().
                        local_dir = root / "local-repair-board"
                        local_dir.mkdir()
                        local_board = local_dir / "board.db"
                        with mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["ext4_mountinfo"]):
                            lk = kanban_connect_mod.connect(db_path=local_board)
                            try:
                                lk.execute("PRAGMA journal_mode=DELETE")
                            finally:
                                lk.close()
                            local_j = local_board.with_name(local_board.name + "-journal")
                            local_j.write_bytes(b"local-unrelated-file")
                            with self.assertRaises(ValueError) as ctx:
                                kanban_connect_mod.repair_db(db_path=local_board)
                            self.assertIn("preserve", str(ctx.exception))
                            self.assertEqual(local_j.read_bytes(), b"local-unrelated-file")
                            local_j.unlink()
                            self.assertEqual(kanban_connect_mod.repair_db(db_path=local_board).status, "ok")

                        # Healthy board & retained WAL board on NFS HOME repair cleanly once no unrelated companions exist.
                        self.assertEqual(kanban_connect_mod.repair_db(db_path=rep_board).status, "ok")
                        wal_rep = kdir / "repair-wal.db"
                        _seed_wal_db(wal_rep, "repair-wal-row")
                        self.assertEqual(kanban_connect_mod.repair_db(db_path=wal_rep).status, "ok")
                        _assert_delete_on_disk(self, wal_rep)

                        # 7. Native connect() handles both empty 0-byte DB + empty 0-byte -journal AND
                        #    populated DELETE DB + interrupted pre-sync zero-magic (512+4 B) -journal.
                        empty_zero_board = kdir / "empty-zero-pair.db"
                        empty_zero_board.write_bytes(b"")
                        empty_zero_board.with_name(empty_zero_board.name + "-journal").write_bytes(b"")
                        kez = kanban_connect_mod.connect(db_path=empty_zero_board)
                        try:
                            self.assertEqual(kez.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                        finally:
                            kez.close()
                        _assert_delete_on_disk(self, empty_zero_board)

                        presync_board = kdir / "presync-interrupted.db"
                        kp = kanban_connect_mod.connect(db_path=presync_board)
                        try:
                            kp.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('p1', 'committed', 'todo', 1700000102)"
                            )
                            kp.commit()
                        finally:
                            kp.close()
                        kanban_connect_mod._INITIALIZED_PATHS.discard(str(presync_board.resolve()))
                        raw_kp = sqlite3.connect(str(presync_board), isolation_level=None)
                        try:
                            raw_kp.execute("BEGIN EXCLUSIVE")
                            raw_kp.execute("UPDATE tasks SET title = 'uncommitted' WHERE id = 'p1'")
                            pj = presync_board.with_name(presync_board.name + "-journal").read_bytes()
                            raw_kp.execute("ROLLBACK")
                        finally:
                            raw_kp.close()
                        sec = struct.unpack_from(">I", pj, 20)[0]
                        presync_board.with_name(presync_board.name + "-journal").write_bytes(pj[: sec + 4])
                        kp2 = kanban_connect_mod.connect(db_path=presync_board)
                        try:
                            self.assertEqual(
                                [(r[0], r[1]) for r in kp2.execute("SELECT id, title FROM tasks").fetchall()],
                                [("p1", "committed")],
                            )
                            kp2.execute(
                                "INSERT INTO tasks (id, title, status, created_at) VALUES ('p2', 'after', 'todo', 1700000103)"
                            )
                            kp2.commit()
                        finally:
                            kp2.close()
                        _assert_delete_on_disk(self, presync_board)

    def test_profile_clone_all_excludes_state_db_journal_without_relaxing_orphan_check(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            profiles_mod = modules["profiles"]
            state_wal_mod = modules["state_wal"]
            apply_cfg = _load_module("cetirun_apply_config_clone_test", APPLY_HELPER)

            hermes_dir = fx["home"] / ".hermes"
            hermes_dir.mkdir(parents=True, exist_ok=True)
            (hermes_dir / "config.yaml").write_text("model: default\n", encoding="utf-8")

            # Seed default profile state.db in DELETE mode plus an interrupted state.db-journal.
            state_db = hermes_dir / "state.db"
            sc = sqlite3.connect(str(state_db), isolation_level=None)
            try:
                sc.execute("PRAGMA journal_mode=DELETE")
                sc.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
                sc.execute("INSERT INTO sessions VALUES ('s1')")
                sc.execute("BEGIN EXCLUSIVE")
                sc.execute("INSERT INTO sessions VALUES ('s2-uncommitted')")
                interrupted_journal = state_db.with_name("state.db-journal").read_bytes()
                sc.execute("ROLLBACK")
            finally:
                sc.close()
            state_db.with_name("state.db-journal").write_bytes(interrupted_journal)

            # Also seed an unrelated existing profile to verify restart scan stays healthy.
            unrelated = hermes_dir / "profiles" / "unrelated"
            unrelated.mkdir(parents=True, exist_ok=True)
            uc = sqlite3.connect(str(unrelated / "state.db"), isolation_level=None)
            try:
                uc.execute("PRAGMA journal_mode=DELETE")
                uc.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            finally:
                uc.close()

            self.assertIn("state.db-journal", profiles_mod._CLONE_ALL_HISTORY_EXCLUDE_ROOT)
            self.assertIn("state.db-journal", profiles_mod._DEFAULT_EXPORT_EXCLUDE_ROOT)
            self.assertIn("response_store.db-journal", profiles_mod._DEFAULT_EXPORT_EXCLUDE_ROOT)

            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(hermes_dir),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
            }
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                    mock.patch.dict(os.environ, env):
                self._reset_caches()
                cloned_dir = profiles_mod.create_profile("cloned-all", clone_from="default", clone_all=True)
                self.assertFalse((cloned_dir / "state.db").exists())
                self.assertFalse((cloned_dir / "state.db-wal").exists())
                self.assertFalse((cloned_dir / "state.db-shm").exists())
                self.assertFalse((cloned_dir / "state.db-journal").exists())

                # Startup scan across default + cloned + unrelated profiles succeeds cleanly.
                self.assertEqual(apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False), [])

                # Orphan rollback journal check itself is NOT relaxed: a stray orphan state.db-journal
                # in a profile without state.db still fails closed with preservation guidance.
                (cloned_dir / "state.db-journal").write_bytes(interrupted_journal)
                with self.assertRaisesRegex(apply_cfg.RetainedWALError, "orphan rollback journal"):
                    apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False)
                self.assertEqual((cloned_dir / "state.db-journal").read_bytes(), interrupted_journal)

    def test_session_db_recovers_spilled_initial_and_quarantine_moves_journal_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fx = self._prepare_unreadable_managed_fixture(root)
            modules = fx["modules"]
            compat_mod = modules["compat_mod"]
            state_mod = modules["state"]
            state_dbfile_mod = modules["state_dbfile"]
            state_wal_mod = modules["state_wal"]
            apply_cfg = _load_module("cetirun_apply_config_session_quarantine_test", APPLY_HELPER)

            # Seed real spilled first-transaction primary + synced init_db_size=0 hot journal.
            seed = root / "spilled-state-seed.db"
            cs = sqlite3.connect(str(seed), isolation_level=None)
            try:
                cs.execute("PRAGMA journal_mode=DELETE")
                cs.execute("PRAGMA cache_size=2")
                cs.execute("BEGIN EXCLUSIVE")
                cs.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, body TEXT)")
                for i in range(40):
                    cs.execute("INSERT INTO big VALUES (?, ?)", (i, "s" * 3500))
                spilled_db_bytes = seed.read_bytes()
                spilled_j_bytes = seed.with_name(seed.name + "-journal").read_bytes()
                cs.execute("ROLLBACK")
            finally:
                cs.close()
            self.assertGreater(len(spilled_db_bytes), 4096)
            self.assertEqual(spilled_db_bytes[:4096], b"\x00" * 4096)

            hermes_dir = fx["home"] / ".hermes"
            spilled_profile = hermes_dir / "profiles" / "runtime-spilled"
            spilled_profile.mkdir(parents=True, exist_ok=True)
            spilled_state = spilled_profile / "state.db"
            spilled_state.write_bytes(spilled_db_bytes)
            spilled_state.with_name("state.db-journal").write_bytes(spilled_j_bytes)

            env = {
                "HOME": str(fx["home"]),
                "HERMES_HOME": str(spilled_profile),
                "HERMES_MANAGED_DIR": str(fx["managed_dir"]),
                "CETIRUN_HERMES_NFS_HOME": "true",
            }
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, self._patched_sys_modules(modules)), \
                    mock.patch.object(compat_mod, "_MOUNTINFO_PATH", fx["nfs_home_mountinfo"]), \
                    mock.patch.dict(os.environ, env):
                self._reset_caches()
                sdb = state_mod.SessionDB(db_path=spilled_state)
                try:
                    sdb.create_session("after-spilled-recovery", source="cli")
                    self.assertFalse(sdb._wal_active)
                    self.assertIsNotNone(sdb.get_session("after-spilled-recovery"))
                finally:
                    sdb.close()
                _assert_delete_on_disk(self, spilled_state)
                self.assertEqual(apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False), [])

                # Direct quarantine_invalid_state_db on a damaged state.db + state.db-journal moves
                # sidecars BEFORE state.db so no crash point can ever strand an orphan state.db-journal.
                corrupt_profile = hermes_dir / "profiles" / "corrupt-with-journal"
                corrupt_profile.mkdir(parents=True, exist_ok=True)
                corrupt_state = corrupt_profile / "state.db"
                corrupt_journal = corrupt_state.with_name("state.db-journal")
                corrupt_state.write_bytes(b"clobbered-page-zero-not-sqlite")
                corrupt_journal.write_bytes(spilled_j_bytes)
                rename_order: list[str] = []
                real_path_rename = Path.rename

                def _recording_rename(self_path: Path, target: Path):
                    if self_path.parent == corrupt_profile:
                        rename_order.append(self_path.name)
                    return real_path_rename(self_path, target)

                with mock.patch.object(Path, "rename", _recording_rename):
                    moved = state_dbfile_mod.quarantine_invalid_state_db(corrupt_state)
                self.assertEqual(rename_order, ["state.db-journal", "state.db"])
                self.assertIsNotNone(moved)
                self.assertFalse(corrupt_state.exists())
                self.assertFalse(corrupt_journal.exists())
                self.assertTrue(moved.exists())
                self.assertTrue(Path(str(moved) + "-journal").exists())
                self.assertEqual(Path(str(moved) + "-journal").read_bytes(), spilled_j_bytes)
                # Startup scan across all profiles stays clean (no orphan state.db-journal left behind).
                self.assertEqual(apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False), [])

                # Imported profile containing empty 0-byte state.db + empty 0-byte state.db-journal:
                # simulate a hard stop RIGHT AFTER the journal rename and BEFORE state.db rename,
                # plus a failed sidecar rename, and verify restart + next SessionDB open both succeed
                # while an unrelated orphan state.db-journal still fails closed untouched.
                imported_empty = hermes_dir / "profiles" / "imported-empty-pair"
                imported_empty.mkdir(parents=True, exist_ok=True)
                imp_state = imported_empty / "state.db"
                imp_journal = imp_state.with_name("state.db-journal")
                imp_state.write_bytes(b"")
                imp_journal.write_bytes(b"")
                self.assertEqual(compat_mod.prepare_imported_profile_for_nfs(imported_empty), [])

                # (a) Failed sidecar rename must NOT rename state.db or leave an orphan state.db-journal.
                def _fail_journal_rename(self_path: Path, target: Path):
                    if self_path == imp_journal:
                        raise PermissionError("simulated sidecar rename failure")
                    return real_path_rename(self_path, target)

                with mock.patch.object(Path, "rename", _fail_journal_rename):
                    self.assertIsNone(state_dbfile_mod.quarantine_invalid_state_db(imp_state))
                self.assertTrue(imp_state.exists())
                self.assertTrue(imp_journal.exists())

                # (a2) NFS lookup error (ESTALE / EIO) while checking state.db-journal or the backup
                #      destination must NOT be mistaken for confirmed absence (unlike Path.exists()),
                #      must NOT rename state.db, and must leave both files intact so retry succeeds.
                real_os_lstat = os.lstat
                for err_no, err_msg in (
                    (errno.ESTALE, "Stale file handle"),
                    (errno.EIO, "Input/output error"),
                ):
                    def _fail_journal_lstat(p, *args, _err_no=err_no, _err_msg=err_msg, **kwargs):
                        if Path(p) == imp_journal:
                            raise OSError(_err_no, _err_msg)
                        return real_os_lstat(p, *args, **kwargs)

                    with mock.patch.object(state_dbfile_mod.os, "lstat", _fail_journal_lstat):
                        self.assertIsNone(state_dbfile_mod.quarantine_invalid_state_db(imp_state))
                    self.assertTrue(imp_state.exists())
                    self.assertTrue(imp_journal.exists())
                    self.assertEqual(list(imported_empty.glob("state.db.zeroed-*.bak*")), [])

                # Also verify through live SessionDB open: ensure_store_delete_for_nfs passes, then
                # ESTALE on state.db-journal lookup inside quarantine_invalid_state_db fails closed
                # without moving state.db or creating an orphan journal.
                with mock.patch.dict(os.environ, {**env, "HERMES_HOME": str(imported_empty)}):
                    self._reset_caches()
                    real_quarantine_fn = state_mod.quarantine_invalid_state_db

                    def _fail_journal_lstat_in_quarantine(p, *args, **kwargs):
                        if Path(p) == imp_journal:
                            raise OSError(errno.ESTALE, "Stale file handle")
                        return real_os_lstat(p, *args, **kwargs)

                    def _wrapped_quarantine(*q_args, **q_kwargs):
                        with mock.patch.object(state_dbfile_mod.os, "lstat", _fail_journal_lstat_in_quarantine):
                            return real_quarantine_fn(*q_args, **q_kwargs)

                    with mock.patch.object(state_mod, "quarantine_invalid_state_db", _wrapped_quarantine):
                        with self.assertRaises(sqlite3.DatabaseError):
                            state_mod.SessionDB(db_path=imp_state)
                self.assertTrue(imp_state.exists())
                self.assertTrue(imp_journal.exists())
                self.assertEqual(list(imported_empty.glob("state.db.zeroed-*.bak*")), [])

                # Lookup error on quarantine destination collision check must also abort safely.
                def _fail_dest_lstat(p, *args, **kwargs):
                    if Path(p).parent == imported_empty and ".bak" in Path(p).name:
                        raise OSError(errno.ESTALE, "Stale file handle")
                    return real_os_lstat(p, *args, **kwargs)

                with mock.patch.object(state_dbfile_mod.os, "lstat", _fail_dest_lstat):
                    self.assertIsNone(state_dbfile_mod.quarantine_invalid_state_db(imp_state))
                self.assertTrue(imp_state.exists())
                self.assertTrue(imp_journal.exists())

                # (b) Hard stop (simulated SIGKILL via BaseException) right before primary rename:
                #     state.db-journal is already archived, state.db stays at live path (no orphan!),
                #     startup reconcile succeeds, and the next SessionDB open completes cleanly.
                class _SimulatedStopBeforePrimaryRename(BaseException):
                    pass

                def _stop_before_primary_rename(self_path: Path, target: Path):
                    if self_path == imp_state:
                        raise _SimulatedStopBeforePrimaryRename("simulated stop before state.db rename")
                    return real_path_rename(self_path, target)

                with mock.patch.object(Path, "rename", _stop_before_primary_rename):
                    with self.assertRaises(_SimulatedStopBeforePrimaryRename):
                        state_dbfile_mod.quarantine_invalid_state_db(imp_state)
                self.assertTrue(imp_state.exists())
                self.assertFalse(imp_journal.exists())
                archived_journals = list(imported_empty.glob("state.db.zeroed-*.bak-journal"))
                self.assertEqual(len(archived_journals), 1)
                self.assertEqual(apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False), [])

                with mock.patch.dict(os.environ, {**env, "HERMES_HOME": str(imported_empty)}):
                    self._reset_caches()
                    sdb_imp = state_mod.SessionDB(db_path=imp_state)
                    try:
                        sdb_imp.create_session("after-interrupted-quarantine", source="cli")
                        self.assertFalse(sdb_imp._wal_active)
                        self.assertIsNotNone(sdb_imp.get_session("after-interrupted-quarantine"))
                    finally:
                        sdb_imp.close()
                _assert_delete_on_disk(self, imp_state)
                self.assertTrue(archived_journals[0].exists())
                self.assertEqual(len(list(imported_empty.glob("state.db.zeroed-*.bak"))), 1)
                self.assertEqual(apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False), [])

                # (c) Unrelated orphan state.db-journal (without state.db) still fails closed untouched.
                orphan_profile = hermes_dir / "profiles" / "unrelated-orphan-journal"
                orphan_profile.mkdir(parents=True, exist_ok=True)
                orphan_j = orphan_profile / "state.db-journal"
                orphan_j.write_bytes(b"")
                with self.assertRaisesRegex(apply_cfg.RetainedWALError, "orphan rollback journal"):
                    apply_cfg.reconcile_retained_wal_databases(hermes_dir, check_only=False)
                with mock.patch.dict(os.environ, {**env, "HERMES_HOME": str(orphan_profile)}):
                    self._reset_caches()
                    with self.assertRaisesRegex(compat_mod.RetainedWALError, "orphan rollback journal"):
                        state_mod.SessionDB(db_path=orphan_profile / "state.db")
                self.assertTrue(orphan_j.exists())


if __name__ == "__main__":
    unittest.main()
