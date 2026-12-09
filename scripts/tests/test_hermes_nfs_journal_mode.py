# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pinned Hermes NFS SQLite journal_mode=delete regression; native cases use MEMORY_HERMES_SOURCE."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "app/cetirun-chart"
APPLY_HELPER = CHART / "agents/hermes/bootstrap/hermes-apply-config.py"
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
        import hermes_cli.config as hermes_config
        import hermes_cli.managed_scope as managed_scope
        import hermes_state
        import hermes_state_wal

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
                # Create the pre-migration WAL DB using real pinned Hermes without managed overlay.
                with mock.patch.dict(os.environ, {"HERMES_HOME": str(work_profile), "HERMES_MANAGED_DIR": absent_managed}):
                    self._reset_caches()
                    self.assertEqual(self.hermes_state_wal.resolve_journal_mode(), "wal")
                    legacy_db = self.hermes_state.SessionDB(db_path=work_db_path)
                    try:
                        legacy_db.create_session("pre-nfs-session", source="cli")
                        self.assertTrue(legacy_db._wal_active)
                    finally:
                        legacy_db.close()

                hdr = work_db_path.read_bytes()[:20]
                self.assertEqual((hdr[18], hdr[19]), (2, 2))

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

                    # Profile config files were untouched; work/state.db header was converted to DELETE.
                    self.assertEqual(work_cfg.read_text(encoding="utf-8"), work_cfg_original)
                    hdr = work_db_path.read_bytes()[:20]
                    self.assertEqual((hdr[18], hdr[19]), (1, 1))

                    # Reopen the converted named-profile state.db through REAL pinned Hermes b200f5bc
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

                    conn = sqlite3.connect(str(work_db_path))
                    try:
                        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                    finally:
                        conn.close()
                    self.assertFalse(work_db_path.with_name("state.db-wal").exists())
                    self.assertFalse(work_db_path.with_name("state.db-shm").exists())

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


if __name__ == "__main__":
    unittest.main()
