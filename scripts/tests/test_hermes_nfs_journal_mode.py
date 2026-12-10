# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pinned Hermes NFS SQLite journal_mode=delete regression; native cases use MEMORY_HERMES_SOURCE."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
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


class NFSSQLiteCompatTests(unittest.TestCase):
    def test_patcher_rejects_unknown_upstream_source_for_all_targets(self):
        patcher = _load_module("test_apply_nfs_sqlite", SQLITE_PATCHER)
        for rel, _, _ in patcher.TARGETS:
            with self.subTest(target=rel), self.assertRaisesRegex(ValueError, "Unsupported Hermes .* source"):
                patcher.prepare_patch(rel, "unexpected upstream content\n")

    def test_prepare_imported_profile_converts_or_rejects_and_ignores_plugin_backups(self):
        helper = _load_module("test_nfs_sqlite", SQLITE_HELPER)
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
                conn = sqlite3.connect(str(db), isolation_level=None)
                try:
                    self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
                    conn.execute("CREATE TABLE items (label TEXT)")
                    conn.execute("INSERT INTO items VALUES (?)", (label,))
                finally:
                    conn.close()
            plugin_ro_backup.chmod(0o444)

            try:
                # Non-NFS: leaves all databases untouched.
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "", "HERMES_MANAGED_DIR": ""}):
                    self.assertEqual(helper.prepare_imported_profile_for_nfs(profile_root), [])
                self.assertEqual(state_db.read_bytes()[18], 2)

                # NFS enabled: converts Hermes stores + cron stores, ignores memories/backup.sqlite
                # and ignores read-only plugin-data/demo/backup.sqlite (plugin_db guards exact selected files).
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                    converted = helper.prepare_imported_profile_for_nfs(profile_root)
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

            # Unconvertible WAL (read-only file) is refused fail-closed.
            bad_root = Path(directory) / "bad-staged"
            bad_root.mkdir()
            bad_db = bad_root / "state.db"
            conn = sqlite3.connect(str(bad_db), isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE items (label TEXT)")
            finally:
                conn.close()
            bad_db.chmod(0o444)
            try:
                with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                    with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                        helper.prepare_imported_profile_for_nfs(bad_root)
            finally:
                bad_db.chmod(0o644)

            # Orphan WAL sidecar without state.db, and orphan WAL sidecar beside an invalid/empty state.db,
            # must both fail closed without deleting recovery files.
            orphan_missing = Path(directory) / "orphan-missing"
            orphan_missing.mkdir()
            orphan_wal = orphan_missing / "state.db-wal"
            orphan_wal.write_bytes(b"recovery-wal-bytes")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    helper.prepare_imported_profile_for_nfs(orphan_missing)
            self.assertEqual(orphan_wal.read_bytes(), b"recovery-wal-bytes")

            orphan_invalid = Path(directory) / "orphan-invalid"
            orphan_invalid.mkdir()
            (orphan_invalid / "state.db").write_bytes(b"truncated")
            orphan_invalid_wal = orphan_invalid / "state.db-wal"
            orphan_invalid_wal.write_bytes(b"recovery-wal-bytes-2")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    helper.prepare_imported_profile_for_nfs(orphan_invalid)
            self.assertEqual(orphan_invalid_wal.read_bytes(), b"recovery-wal-bytes-2")

            # Governed HOME boundary: files outside HOME or on a different mount (st_dev) are left alone.
            home_dir = Path(directory) / "agent-home"
            hermes_home = home_dir / ".hermes"
            scratch_dir = Path(directory) / "local-scratch"
            submount_dir = home_dir / "scratch-mount"
            for folder in (hermes_home, scratch_dir, submount_dir):
                folder.mkdir(parents=True)
            home_wal = home_dir / "workspace/board.db"
            scratch_wal = scratch_dir / "board.db"
            submount_wal = submount_dir / "board.db"
            for db in (home_wal, scratch_wal, submount_wal):
                db.parent.mkdir(parents=True, exist_ok=True)
                c = sqlite3.connect(str(db), isolation_level=None)
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                    c.execute("CREATE TABLE t (x INT)")
                finally:
                    c.close()
            with mock.patch.dict(os.environ, {
                "HOME": str(home_dir),
                "HERMES_HOME": str(hermes_home),
                "CETIRUN_HERMES_NFS_HOME": "true",
            }):
                self.assertTrue(helper.is_path_on_governed_home(home_wal))
                self.assertFalse(helper.is_path_on_governed_home(scratch_wal))
                # Scratch WAL board is untouched by ensure_store_delete_for_nfs.
                self.assertFalse(helper.ensure_store_delete_for_nfs(scratch_wal))
                self.assertEqual(scratch_wal.read_bytes()[18], 2)
                # Different st_dev under HOME (e.g. an emptyDir submount) is also excluded.
                real_stat = os.stat
                submount_resolved = Path(os.path.realpath(submount_dir))

                def fake_stat(p, *args, **kwargs):
                    st = real_stat(p, *args, **kwargs)
                    candidate = Path(os.path.abspath(os.fspath(p)))
                    if candidate == submount_resolved or candidate.is_relative_to(submount_resolved):
                        return os.stat_result((
                            st.st_mode, st.st_ino, st.st_dev + 99999, st.st_nlink,
                            st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
                        ))
                    return st

                with mock.patch.object(helper.os, "stat", side_effect=fake_stat):
                    self.assertFalse(helper.is_path_on_governed_home(submount_wal))
                    self.assertFalse(helper.ensure_store_delete_for_nfs(submount_wal))
                self.assertEqual(submount_wal.read_bytes()[18], 2)

                # Transient single stat failure on an in-HOME WAL store retries and converts instead of skipping.
                home_wal_resolved = Path(os.path.realpath(home_wal))
                failed_once = {"done": False}

                def flaky_once_stat(p, *args, **kwargs):
                    if Path(os.path.abspath(os.fspath(p))) == home_wal_resolved and not failed_once["done"]:
                        failed_once["done"] = True
                        raise OSError("transient ESTALE")
                    return real_stat(p, *args, **kwargs)

                with mock.patch.object(helper.os, "stat", side_effect=flaky_once_stat):
                    self.assertTrue(helper.is_path_on_governed_home(home_wal))
                    self.assertTrue(helper.ensure_store_delete_for_nfs(home_wal))
                _assert_delete_on_disk(self, home_wal)

                # Persistent stat failure on an in-HOME store refuses fail-closed instead of returning False.
                persistent_wal = home_dir / "workspace/unverifiable.db"
                c = sqlite3.connect(str(persistent_wal), isolation_level=None)
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                    c.execute("CREATE TABLE t (x INT)")
                finally:
                    c.close()
                persistent_resolved = Path(os.path.realpath(persistent_wal))

                def persistent_fail_stat(p, *args, **kwargs):
                    if Path(os.path.abspath(os.fspath(p))) == persistent_resolved:
                        raise OSError("persistent EIO")
                    return real_stat(p, *args, **kwargs)

                with mock.patch.object(helper.os, "stat", side_effect=persistent_fail_stat):
                    with self.assertRaisesRegex(ValueError, "cannot verify governed HOME mount device"):
                        helper.is_path_on_governed_home(persistent_wal)
                    with self.assertRaisesRegex(ValueError, "cannot verify governed HOME mount device"):
                        helper.ensure_store_delete_for_nfs(persistent_wal)
                self.assertEqual(persistent_wal.read_bytes()[18], 2)

                # Live path must never swallow DatabaseError after observing WAL with no sidecars.
                live_err_db = home_dir / "workspace/live-err.db"
                c = sqlite3.connect(str(live_err_db), isolation_level=None)
                try:
                    c.execute("PRAGMA journal_mode=WAL")
                    c.execute("CREATE TABLE t (x INT)")
                finally:
                    c.close()
                self.assertFalse(live_err_db.with_name(live_err_db.name + "-wal").exists())

                class _FailingCheckpointConn:
                    def execute(self, sql, *args, **kwargs):
                        cur = mock.MagicMock()
                        if sql == "PRAGMA journal_mode":
                            cur.fetchone.return_value = ("wal",)
                            return cur
                        if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
                            raise sqlite3.DatabaseError("database disk image is malformed")
                        return cur

                    def close(self):
                        pass

                with mock.patch.object(helper.sqlite3, "connect", return_value=_FailingCheckpointConn()):
                    with self.assertRaisesRegex(ValueError, "exclusive conversion failed: database disk image is malformed"):
                        helper.ensure_store_delete_for_nfs(live_err_db)

            # Optional memory-fallback stores (response_store.db / runs_idempotency.db):
            # non-symlink directories without recovery sidecars are skipped so native constructors can
            # fall back to :memory:, while orphan sidecars, symlinks, unreadable files, and required
            # stores as directories are all refused fail-closed.
            opt_root = Path(directory) / "optional-fallback"
            opt_root.mkdir()
            (opt_root / "response_store.db").mkdir()
            (opt_root / "runs_idempotency.db").mkdir()
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                self.assertEqual(helper.prepare_imported_profile_for_nfs(opt_root), [])

            opt_wal = opt_root / "response_store.db-wal"
            opt_wal.write_bytes(b"orphan-response-wal")
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                    helper.prepare_imported_profile_for_nfs(opt_root)
            self.assertEqual(opt_wal.read_bytes(), b"orphan-response-wal")
            opt_wal.unlink()

            sym_root = Path(directory) / "optional-symlink"
            sym_root.mkdir()
            target_dir = Path(directory) / "external-dir"
            target_dir.mkdir()
            (sym_root / "response_store.db").symlink_to(target_dir)
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "database path is a symlink"):
                    helper.prepare_imported_profile_for_nfs(sym_root)

            req_dir_root = Path(directory) / "required-dir"
            req_dir_root.mkdir()
            (req_dir_root / "state.db").mkdir()
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "true"}):
                with self.assertRaisesRegex(ValueError, "database path is not a regular file"):
                    helper.prepare_imported_profile_for_nfs(req_dir_root)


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
        managed_yaml, _ = _render_nfs_hermes_chart()
        patcher = _load_module("native_apply_nfs_sqlite", SQLITE_PATCHER)
        compat_mod = _load_module("cetirun_compat.nfs_sqlite", SQLITE_HELPER)
        compat_pkg = types.ModuleType("cetirun_compat")
        compat_pkg.nfs_sqlite = compat_mod

        patched_sources = {}
        for rel, _, _ in patcher.TARGETS:
            original = (self.source / rel).read_text(encoding="utf-8")
            patched = patcher.prepare_patch(rel, original)
            # Re-running the patcher must be idempotent for every target.
            self.assertEqual(patcher.prepare_patch(rel, patched), patched)
            patched_sources[rel] = patched

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Load patched modules from temporary files without mutating MEMORY_HERMES_SOURCE.
            patched_profiles_file = root / "patched_profiles.py"
            patched_profiles_file.write_text(patched_sources["hermes_cli/profiles.py"], encoding="utf-8")
            profiles_mod = _load_module("cetirun_patched_hermes_profiles", patched_profiles_file)

            patched_plugin_file = root / "patched_plugin_storage.py"
            patched_plugin_file.write_text(patched_sources["plugins/plugin_storage.py"], encoding="utf-8")
            plugin_storage_mod = _load_module("cetirun_patched_plugin_storage", patched_plugin_file)

            patched_kanban_file = root / "patched_kanban_db_connect.py"
            patched_kanban_file.write_text(patched_sources["hermes_cli/kanban_db_connect.py"], encoding="utf-8")
            kanban_connect_mod = _load_module("cetirun_patched_kanban_connect", patched_kanban_file)

            patched_state_wal_file = root / "patched_hermes_state_wal.py"
            patched_state_wal_file.write_text(patched_sources["hermes_state_wal.py"], encoding="utf-8")
            state_wal_mod = _load_module("cetirun_patched_hermes_state_wal", patched_state_wal_file)

            home = root / "home"
            hermes_dir = home / ".hermes"
            managed_dir = root / "managed"
            archive_stage = root / "disk-export/exported-disk"
            for folder in (hermes_dir, managed_dir, archive_stage):
                folder.mkdir(parents=True)
            (managed_dir / "config.yaml").write_text(managed_yaml, encoding="utf-8")
            (managed_dir / "config.yaml").chmod(0o444)

            absent_managed = str(root / "no-managed-dir")
            with mock.patch.object(self.hermes_state_wal, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=False), \
                    mock.patch.dict(sys.modules, {
                        "cetirun_compat": compat_pkg,
                        "cetirun_compat.nfs_sqlite": compat_mod,
                        "hermes_state_wal": state_wal_mod,
                    }):
                # Build a realistic disk-backed Hermes profile export containing:
                # 1. WAL state.db + built-in cron DBs
                # 2. A plugin data.db + an unrelated read-only backup.sqlite beside it
                # 3. A workspace Kanban board (selected via HERMES_KANBAN_DB) + an unrelated workspace WAL file
                workspace_kanban = archive_stage / "workspace/project/kanban.db"
                workspace_other = archive_stage / "workspace/project/scratch.sqlite"
                plugin_active = archive_stage / "plugin-data/my-plugin/data.db"
                plugin_backup = archive_stage / "plugin-data/my-plugin/backup.sqlite"

                with mock.patch.dict(os.environ, {
                    "HERMES_HOME": str(archive_stage),
                    "HERMES_MANAGED_DIR": absent_managed,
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

                    # Seed workspace Kanban board via real pinned Hermes Kanban connect in WAL mode.
                    kb_conn = kanban_connect_mod.connect()
                    try:
                        kb_conn.execute(
                            "INSERT INTO tasks (id, title, status, created_at) VALUES ('t-1', 'from-disk', 'todo', 1700000000)"
                        )
                        kb_conn.commit()
                    finally:
                        kb_conn.close()

                    # Seed plugin active store via plugin_db() in WAL mode, plus an unrelated backup.sqlite.
                    p_conn = plugin_storage_mod.plugin_db("my-plugin")
                    try:
                        p_conn.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
                        p_conn.execute("INSERT INTO kv VALUES ('from', 'disk')")
                        p_conn.commit()
                    finally:
                        p_conn.close()

                for extra_wal, tag in ((plugin_backup, "plugin-backup"), (workspace_other, "workspace-scratch")):
                    extra_wal.parent.mkdir(parents=True, exist_ok=True)
                    c = sqlite3.connect(str(extra_wal), isolation_level=None)
                    try:
                        c.execute("PRAGMA journal_mode=WAL")
                        c.execute("CREATE TABLE notes (tag TEXT)")
                        c.execute("INSERT INTO notes VALUES (?)", (tag,))
                    finally:
                        c.close()

                for wal_db in (workspace_kanban, plugin_active, plugin_backup, workspace_other):
                    self.assertEqual(wal_db.read_bytes()[18], 2, f"expected WAL on {wal_db}")

                (archive_stage / "config.yaml").write_text(
                    yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
                )
                good_archive = root / "disk-profile.tar.gz"
                with tarfile.open(good_archive, "w:gz") as tar:
                    tar.add(archive_stage, arcname="exported-disk")

                # Runtime import into an already-running NFS Agent converts per-profile stores before activation
                # without touching unrelated plugin backups or arbitrary workspace files.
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
                # Make backup.sqlite read-only to prove unused suffix-matching files never block import or plugin_db.
                imported_plugin_backup.chmod(0o444)
                try:
                    # Before plugin_db / kanban connect, backup and scratch remain untouched in WAL mode.
                    self.assertEqual(imported_plugin_backup.read_bytes()[18], 2)
                    self.assertEqual(imported_ws_other.read_bytes()[18], 2)

                    # Reopen sessions, cron stores, plugin_db("my-plugin"), and workspace HERMES_KANBAN_DB on NFS.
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

                        # Opening plugin_db("my-plugin") converts ONLY data.db to DELETE while preserving rows;
                        # read-only backup.sqlite beside it stays untouched in WAL mode.
                        p_reopened = plugin_storage_mod.plugin_db("my-plugin")
                        try:
                            self.assertEqual(p_reopened.execute("SELECT k, v FROM kv").fetchall(), [("from", "disk")])
                            p_reopened.execute("INSERT INTO kv VALUES ('after', 'nfs')")
                            p_reopened.commit()
                        finally:
                            p_reopened.close()

                        # Opening the workspace Kanban board via HERMES_KANBAN_DB converts ONLY that board
                        # to DELETE before writable use while preserving rows; scratch.sqlite stays untouched.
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
                    # Unrelated files beside plugin data.db and inside workspace remain untouched!
                    self.assertEqual(imported_plugin_backup.read_bytes()[18], 2)
                    self.assertEqual(imported_ws_other.read_bytes()[18], 2)

                    # Fail-closed check: a locked WAL Kanban board on governed NFS HOME refuses writable open.
                    locked_board = home / "locked-workspace/kanban.db"
                    locked_board.parent.mkdir(parents=True)
                    blocker = sqlite3.connect(str(locked_board), isolation_level=None)
                    try:
                        blocker.execute("PRAGMA journal_mode=WAL")
                        blocker.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
                        blocker.execute("INSERT INTO tasks VALUES ('held')")
                        blocker.execute("BEGIN")
                        blocker.execute("SELECT COUNT(*) FROM tasks").fetchone()
                        with mock.patch.dict(os.environ, {
                            "HOME": str(home),
                            "HERMES_HOME": str(imported_dir),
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

                    # Linux POSIX lock preservation: opening a second connection to an already-open
                    # plugin_db() or Kanban board must NOT release POSIX fcntl locks held by the first connection.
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

                    with mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "HERMES_HOME": str(imported_dir),
                        "HERMES_MANAGED_DIR": str(managed_dir),
                        "CETIRUN_HERMES_NFS_HOME": "true",
                        "HERMES_KANBAN_DB": str(imported_ws_kanban),
                    }):
                        self._reset_caches()
                        p1 = plugin_storage_mod.plugin_db("my-plugin")
                        try:
                            p1.execute("BEGIN IMMEDIATE")
                            p1.execute("INSERT OR REPLACE INTO kv VALUES ('lock', 'held')")
                            self.assertFalse(_other_process_can_exclusive_lock(imported_plugin_active))
                            # Second open of the same plugin store must not cancel p1's POSIX lock.
                            p2 = plugin_storage_mod.plugin_db("my-plugin")
                            p2.close()
                            self.assertFalse(
                                _other_process_can_exclusive_lock(imported_plugin_active),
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
                            self.assertFalse(_other_process_can_exclusive_lock(imported_ws_kanban))
                            # Second connect() on the same Kanban board must not cancel k1's POSIX lock.
                            k2 = kanban_connect_mod.connect()
                            k2.close()
                            self.assertFalse(
                                _other_process_can_exclusive_lock(imported_ws_kanban),
                                "second kanban connect() released first connection's POSIX lock",
                            )
                            k1.execute("ROLLBACK")
                        finally:
                            k1.close()

                    # Local scratch Kanban board (outside governed NFS HOME): closed WAL is NOT rewritten,
                    # and an already-open healthy WAL board is NOT refused under native handling.
                    scratch_kanban = root / "local-scratch/kanban.db"
                    scratch_kanban.parent.mkdir(parents=True)
                    with mock.patch.dict(os.environ, {
                        "HOME": str(home),
                        "HERMES_HOME": str(archive_stage),
                        "HERMES_MANAGED_DIR": absent_managed,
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
                        "HERMES_HOME": str(imported_dir),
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

                    # In-memory fallback for ResponseStore and RunIdempotencyStore when disk open fails:
                    # managed database.journal_mode=delete must NOT reject :memory: connections, while
                    # still enforcing DELETE on file-backed stores (both vulnerable and fixed SQLite paths).
                    from gateway.platforms.api_server_response_store import ResponseStore
                    from gateway.platforms.api_server_run_idempotency import RunIdempotencyStore

                    unopenable_dir = root / "unopenable-dir-as-db"
                    unopenable_dir.mkdir()
                    for vuln in (False, True):
                        with self.subTest(wal_reset_vulnerable=vuln), \
                                mock.patch.object(state_wal_mod, "is_sqlite_wal_reset_vulnerable", return_value=vuln), \
                                mock.patch.dict(os.environ, {
                                    "HOME": str(home),
                                    "HERMES_HOME": str(imported_dir),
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
                finally:
                    imported_plugin_backup.chmod(0o644)

                # Orphan WAL sidecar without state.db in an imported archive must abort before activation
                # and preserve the recovery file without deleting it.
                orphan_stage = root / "orphan-export/orphan-disk"
                orphan_stage.mkdir(parents=True)
                (orphan_stage / "state.db-wal").write_bytes(b"orphan-wal-frame-data")
                orphan_archive = root / "orphan-profile.tar.gz"
                with tarfile.open(orphan_archive, "w:gz") as tar:
                    tar.add(orphan_stage, arcname="orphan-disk")
                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(hermes_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
                }):
                    self._reset_caches()
                    with self.assertRaisesRegex(ValueError, "orphan WAL sidecar"):
                        profiles_mod.import_profile(str(orphan_archive), name="rejected-orphan")
                self.assertFalse((hermes_dir / "profiles/rejected-orphan").exists())
                # Original archive recovery payload remains intact.
                with tarfile.open(orphan_archive, "r:gz") as tar:
                    self.assertIn("orphan-disk/state.db-wal", tar.getnames())

                # Unconvertible WAL archive (corrupted bytes with SQLite WAL header) must abort before activation.
                bad_stage = root / "bad-export/bad-disk"
                bad_stage.mkdir(parents=True)
                bad_header = bytearray(b"SQLite format 3\x00" + b"\x00" * 84)
                bad_header[18] = 2
                bad_header[19] = 2
                (bad_stage / "state.db").write_bytes(bytes(bad_header))
                bad_archive = root / "bad-profile.tar.gz"
                with tarfile.open(bad_archive, "w:gz") as tar:
                    tar.add(bad_stage, arcname="bad-disk")

                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(hermes_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
                }):
                    self._reset_caches()
                    with self.assertRaisesRegex(ValueError, "RetainedSQLiteWALDatabase"):
                        profiles_mod.import_profile(str(bad_archive), name="rejected-disk")
                self.assertFalse((hermes_dir / "profiles/rejected-disk").exists())


if __name__ == "__main__":
    unittest.main()
