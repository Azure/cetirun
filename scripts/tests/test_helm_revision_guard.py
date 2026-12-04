# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Run the post-renderer against a synthetic Helm history command."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.tests.test_full_deployment import DEPLOY


GUARD = Path(__file__).resolve().parents[1] / "helm_revision_guard.py"


class HelmRevisionGuardTests(unittest.TestCase):
    def run_guard(self, history, *, exit_code=0, tls_metadata=None, expected_status=None):
        with tempfile.TemporaryDirectory() as temporary:
            command = Path(temporary) / "helm"
            command.write_text(f"#!{sys.executable}\nimport os, sys\nprint(os.environ['CETIRUN_TEST_HISTORY'])\nsys.exit({exit_code})\n")
            command.chmod(0o700)
            tls_args = []
            if expected_status is not None:
                tls_args += ["--expected-status", expected_status]
            if tls_metadata is not None:
                kubectl = Path(temporary) / "kubectl"
                kubectl.write_text(f"#!{sys.executable}\nimport os\nprint(os.environ['CETIRUN_TEST_TLS_METADATA'])\n")
                kubectl.chmod(0o700)
                tls_args += ["--tls-secret-namespace", "ingress", "--tls-secret-name", "cetirun-tls",
                            "--tls-secret-uid", "tls-uid", "--tls-secret-resource-version", "11"]
            return subprocess.run([sys.executable, "-B", str(GUARD), "--expected-revision", "7", "--release", "example",
                                   "--namespace", "example", "--context", "synthetic", *tls_args],
                                  input="---\nkind: ConfigMap\nmetadata: {name: example}\n", text=True, capture_output=True,
                                  env={**os.environ, "PATH": temporary, "CETIRUN_TEST_HISTORY": json.dumps(history),
                                       "CETIRUN_TEST_TLS_METADATA": json.dumps(tls_metadata)}, timeout=10)

    def test_current_revision_passes_manifest_through_unchanged(self):
        result = self.run_guard([{"revision": 7, "status": "deployed"}])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "---\nkind: ConfigMap\nmetadata: {name: example}\n")

    def test_competing_or_missing_history_emits_no_manifest(self):
        for history in ([], {}, [{"revision": 8, "status": "deployed"}],
                        [{"revision": 7, "status": "failed"}],
                        [{"revision": 7, "status": "pending-upgrade"}],
                        [{"revision": 7, "status": "deployed"}, {"revision": 8, "status": "failed"}],
                        [{"status": "deployed"}]):
            with self.subTest(history=history):
                result = self.run_guard(history)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_explicit_recovery_requires_the_exact_failed_revision(self):
        history = [{"revision": 6, "status": "deployed"}, {"revision": 7, "status": "failed"}]
        accepted = self.run_guard(history, expected_status="failed")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(accepted.stdout, "---\nkind: ConfigMap\nmetadata: {name: example}\n")
        for actual in (
            [{"revision": 7, "status": "deployed"}],
            [{"revision": 7, "status": "pending-upgrade"}],
            [*history, {"revision": 8, "status": "failed"}],
            [*history, {"revision": 8, "status": "deployed"}],
            [*history, {"revision": 8, "status": "pending-upgrade"}],
        ):
            with self.subTest(history=actual):
                refused = self.run_guard(actual, expected_status="failed")
                self.assertNotEqual(refused.returncode, 0)
                self.assertEqual(refused.stdout, "")
        refused = self.run_guard(history, expected_status="failed",
                                 tls_metadata={"uid": "tls-uid", "resourceVersion": "12"})
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stdout, "")

    def test_retained_tls_rotation_after_data_read_blocks_manifest_release(self):
        original = {"uid": "tls-uid", "resourceVersion": "11"}
        for current in (original, {**original, "resourceVersion": "12"}, {**original, "uid": "replacement"},
                        {**original, "deletionTimestamp": "synthetic"}, {}, "private-error-marker"):
            with self.subTest(current=current):
                result = self.run_guard([{"revision": 7, "status": "deployed"}], tls_metadata=current)
                self.assertEqual(result.returncode == 0, current == original, result.stderr)
                if current == original:
                    self.assertIn("kind: ConfigMap", result.stdout)
                else:
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("private-error-marker", result.stderr)

    def test_unavailable_history_does_not_disclose_command_output(self):
        result = self.run_guard({"synthetic-private-diagnostic": "not-for-the-manifest"}, exit_code=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("synthetic-private-diagnostic", result.stderr)

    @unittest.skipUnless(shutil.which("helm"), "requires existing Helm")
    def test_installed_helm_executes_guard_without_global_plugin_changes(self):
        real_helm = shutil.which("helm")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            chart = root / "chart"
            (chart / "templates").mkdir(parents=True)
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: example\nversion: 0.1.0\n")
            (chart / "templates" / "config.yaml").write_text("apiVersion: v1\nkind: ConfigMap\nmetadata: {name: guarded}\n")
            commands = root / "bin"
            commands.mkdir()
            helm = commands / "helm"
            helm.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                            "if sys.argv[1:2] == ['history']:\n"
                            " print(os.environ['CETIRUN_TEST_HISTORY'])\n"
                            "elif 'template' in sys.argv or sys.argv[1:2] == ['version']:\n"
                            f" os.execv({real_helm!r}, [{real_helm!r}, *sys.argv[1:]])\n"
                            "else:\n raise SystemExit('unexpected live Helm operation')\n")
            helm.chmod(0o700)
            global_plugins = root / "global-plugins"
            global_plugins.mkdir()
            marker = global_plugins / "preserved-marker"
            marker.write_text("unchanged")
            driver = DEPLOY.Deployment({"target": {"context": "synthetic", "kubeconfig": os.devnull}}, {}, root)
            guard_args = ["--expected-revision", "7", "--release", "example", "--namespace", "example", "--context", "synthetic"]
            args = ["template", "example", str(chart), "--post-renderer", str(GUARD),
                    *["--post-renderer-args=" + value for value in guard_args]]
            with patch.dict(os.environ, PATH=str(commands) + os.pathsep + os.environ.get("PATH", ""),
                            HELM_PLUGINS=str(global_plugins), KUBECONFIG=os.devnull,
                            HELM_REGISTRY_CONFIG=os.devnull, HELM_REPOSITORY_CONFIG=os.devnull):
                for revision in (7, 8):
                    os.environ["CETIRUN_TEST_HISTORY"] = json.dumps([{"revision": revision, "status": "deployed"}])
                    if revision == 7:
                        self.assertIn("name: guarded", driver.helm(*args))
                    else:
                        with self.assertRaises(DEPLOY.DeploymentCommandError):
                            driver.helm(*args)
                    self.assertEqual(os.environ["HELM_PLUGINS"], str(global_plugins))
                    self.assertEqual(list(global_plugins.iterdir()), [marker])
                    self.assertEqual(marker.read_text(), "unchanged")
                    self.assertFalse(list(root.glob("helm-revision-guard-*")))

    def test_helm_three_keeps_executable_guard_and_unknown_versions_fail_before_write(self):
        driver = DEPLOY.Deployment({"target": {"context": "synthetic"}}, {}, None)
        args = ("upgrade", "example", "--post-renderer", str(GUARD))
        with patch.object(driver, "run", side_effect=["v3.19.0", "manifest"]) as run:
            self.assertEqual(driver.helm(*args), "manifest")
            self.assertIn(str(GUARD), run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs, {})
        for version in ("", "private-error-marker", "v5.0.0"):
            with self.subTest(version=version), patch.object(driver, "run", return_value=version) as run:
                with self.assertRaisesRegex(ValueError, "requires Helm 3 or 4"):
                    driver.helm(*args)
                self.assertEqual(len(run.call_args_list), 1)
                self.assertEqual(run.call_args.args[0][:2], ["helm", "version"])


if __name__ == "__main__":
    unittest.main()
