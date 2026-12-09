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
IMPORT_HELPER = COMPAT_DIR / "nfs_profile_import.py"
IMPORT_PATCHER = COMPAT_DIR / "apply_nfs_profile_import.py"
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
    spec.loader.exec_module(module)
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


class NFSProfileImportCompatTests(unittest.TestCase):
    def test_patcher_rejects_unknown_upstream_source(self):
        patcher = _load_module("test_apply_nfs_profile_import", IMPORT_PATCHER)
        with self.assertRaisesRegex(ValueError, "Unsupported Hermes profiles source"):
            patcher.prepare_patch("unexpected profiles.py content\n")

    def test_prepare_imported_profile_converts_or_rejects_when_nfs_enabled(self):
        helper = _load_module("test_nfs_profile_import", IMPORT_HELPER)
        with tempfile.TemporaryDirectory() as directory:
            profile_root = Path(directory) / "staged"
            (profile_root / "cron").mkdir(parents=True)
            (profile_root / "memories").mkdir(parents=True)
            state_db = profile_root / "state.db"
            cron_exec = profile_root / "cron/executions.db"
            cron_deliv = profile_root / "cron/deliveries.db"
            cron_note = profile_root / "cron/notepad.db"
            user_backup = profile_root / "memories/backup.sqlite"

            for db, label in (
                (state_db, "state"),
                (cron_exec, "exec"),
                (cron_deliv, "deliv"),
                (cron_note, "note"),
                (user_backup, "backup"),
            ):
                conn = sqlite3.connect(str(db), isolation_level=None)
                try:
                    self.assertEqual(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower(), "wal")
                    conn.execute("CREATE TABLE items (label TEXT)")
                    conn.execute("INSERT INTO items VALUES (?)", (label,))
                finally:
                    conn.close()

            # Non-NFS: leaves all databases untouched.
            with mock.patch.dict(os.environ, {"CETIRUN_HERMES_NFS_HOME": "", "HERMES_MANAGED_DIR": ""}):
                self.assertEqual(helper.prepare_imported_profile_for_nfs(profile_root), [])
            self.assertEqual(state_db.read_bytes()[18], 2)

            # NFS enabled: converts Hermes stores + cron stores, ignores memories/backup.sqlite.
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

    def test_runtime_profile_import_converts_wal_stores_and_rejects_unconvertible_archives(self):
        managed_yaml, _ = _render_nfs_hermes_chart()
        patcher = _load_module("native_apply_nfs_profile_import", IMPORT_PATCHER)
        compat_mod = _load_module("cetirun_compat.nfs_profile_import", IMPORT_HELPER)
        compat_pkg = types.ModuleType("cetirun_compat")
        compat_pkg.nfs_profile_import = compat_mod

        original_profiles = (self.source / "hermes_cli/profiles.py").read_text(encoding="utf-8")
        patched_profiles_src = patcher.prepare_patch(original_profiles)
        # Re-running the patcher must be idempotent.
        self.assertEqual(patcher.prepare_patch(patched_profiles_src), patched_profiles_src)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Load patched hermes_cli/profiles.py from a temporary file without mutating MEMORY_HERMES_SOURCE.
            patched_profiles_file = root / "patched_profiles.py"
            patched_profiles_file.write_text(patched_profiles_src, encoding="utf-8")
            profiles_mod = _load_module("cetirun_patched_hermes_profiles", patched_profiles_file)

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
                    mock.patch.dict(sys.modules, {"cetirun_compat": compat_pkg, "cetirun_compat.nfs_profile_import": compat_mod}):
                # Build a realistic disk-backed Hermes profile export archive containing WAL state.db + cron DBs.
                with mock.patch.dict(os.environ, {"HERMES_HOME": str(archive_stage), "HERMES_MANAGED_DIR": absent_managed}):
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
                (archive_stage / "config.yaml").write_text(
                    yaml.safe_dump({"database": {"journal_mode": "wal"}}, sort_keys=False), encoding="utf-8",
                )
                good_archive = root / "disk-profile.tar.gz"
                with tarfile.open(good_archive, "w:gz") as tar:
                    tar.add(archive_stage, arcname="exported-disk")

                # Runtime import into an already-running NFS Agent converts all WAL stores before activation.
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

                # First session and cron operations under the imported profile stay in DELETE mode with all rows intact.
                with mock.patch.dict(os.environ, {
                    "HOME": str(home),
                    "HERMES_HOME": str(imported_dir),
                    "HERMES_MANAGED_DIR": str(managed_dir),
                    "CETIRUN_HERMES_NFS_HOME": "true",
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
                for db in expected_dbs:
                    _assert_delete_on_disk(self, db)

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
