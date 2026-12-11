# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Qualify cron synchronization with a prebuilt, pinned native Hermes install."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


INSTALL = os.environ.get("CETIADMIN_TEST_HERMES_INSTALL_DIR", "")
PYTHON = os.environ.get("CETIADMIN_TEST_HERMES_PYTHON", "")
SCRIPT = Path(__file__).resolve().parents[1] / "assets/scripts/cron_sync.py"


@unittest.skipUnless(INSTALL and PYTHON, "set the pinned native Hermes install and Python")
class NativeCronSyncTests(unittest.TestCase):
    def test_create_restart_pause_and_resume_keep_one_native_job(self):
        with tempfile.TemporaryDirectory(prefix="cetiadmin-native-cron-") as directory:
            root = Path(directory)
            home = root / "home/.hermes"
            home.mkdir(parents=True, mode=0o700)
            config = {
                "instance": {"name": "example", "namespace": "cetirun-example", "uid": "synthetic-agent"},
                "monitor": {"enabled": True, "schedule": "every 30m", "timezone": "UTC", "deliver": "local"},
            }
            path = root / "monitor.json"
            env = {
                "PATH": os.defpath, "HOME": str(home.parent), "HERMES_HOME": str(home),
                "HERMES_INSTALL_DIR": INSTALL, "PYTHONPATH": INSTALL, "PYTHONDONTWRITEBYTECODE": "1",
            }
            job = None
            for enabled, expected in [(True, "created"), (True, "unchanged"), (False, "paused"), (True, "updated"), (True, "unchanged")]:
                config["monitor"]["enabled"] = enabled
                path.write_text(json.dumps(config))
                result = subprocess.run([PYTHON, "-B", str(SCRIPT), "--config", str(path)],
                                        env=env, cwd=root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stderr, "")
                value = json.loads(result.stdout)
                self.assertEqual(value["status"], expected)
                job = job or value["jobId"]
                self.assertEqual(value["jobId"], job)
            jobs = json.loads((home / "cron/jobs.json").read_text())["jobs"]
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["id"], job)
            self.assertTrue(jobs[0]["enabled"])
            self.assertEqual(jobs[0]["skills"], ["cetiadmin"])

    def test_a_create_that_did_not_finish_is_settled_at_the_next_start(self):
        # The two ways a create can stop after its binding was saved, made with the native API: Hermes saved the
        # job paused with the creation marker, or no job. Each next start ends with one job, the one that exists.
        with tempfile.TemporaryDirectory(prefix="cetiadmin-native-cron-") as directory:
            root = Path(directory)
            home = root / "home/.hermes"
            home.mkdir(parents=True, mode=0o700)
            path = root / "monitor.json"
            path.write_text(json.dumps({
                "instance": {"name": "example", "namespace": "cetirun-example", "uid": "synthetic-agent"},
                "monitor": {"enabled": True, "schedule": "every 30m", "timezone": "UTC", "deliver": "local"},
            }))
            env = {
                "PATH": os.defpath, "HOME": str(home.parent), "HERMES_HOME": str(home), "HERMES_TIMEZONE": "UTC",
                "HERMES_INSTALL_DIR": INSTALL, "PYTHONPATH": INSTALL, "PYTHONDONTWRITEBYTECODE": "1",
            }
            binding = home / "cetiadmin/cron-binding.json"

            def sync():
                result = subprocess.run([PYTHON, "-B", str(SCRIPT), "--config", str(path)],
                                        env=env, cwd=root, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout)
                return json.loads(result.stdout)

            def native(call):
                subprocess.run([PYTHON, "-B", "-c", "from cron import jobs; jobs." + call],
                               env=env, cwd=root, capture_output=True, text=True, timeout=30, check=True)

            def unbind():
                binding.write_text(json.dumps({**json.loads(binding.read_text()), "phase": "creating", "jobId": None}))

            first = sync()["jobId"]
            # Hermes saved the job paused with the marker, and the binding did not get its ID.
            native(f"pause_job({first!r}, reason='CetiAdmin binding awaiting readback')")
            unbind()
            result = sync()
            self.assertEqual((result["status"], result["jobId"]), ("created", first))
            # The create stopped before Hermes saved a job.
            native(f"remove_job({first!r})")
            unbind()
            result = sync()
            self.assertEqual(result["status"], "created")
            jobs = json.loads((home / "cron/jobs.json").read_text())["jobs"]
            self.assertEqual([job["id"] for job in jobs], [result["jobId"]])
            self.assertTrue(jobs[0]["enabled"])
            self.assertEqual(json.loads(binding.read_text())["jobId"], result["jobId"])


if __name__ == "__main__":
    unittest.main()
