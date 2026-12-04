# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Offline source pin and fail-closed download checks for the packaged Helm CLI."""

import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare_helm_source


class HelmSourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name) / "source"
        self.payload = b"synthetic pinned source archive"
        self.manifest = {"helm": {
            "version": "3.22.0",
            "sourceArchive": {
                "url": "https://github.com/helm/helm/archive/" + "a" * 40 + ".tar.gz",
                "sha256": hashlib.sha256(self.payload).hexdigest(),
                "gitCommit": "a" * 40,
            },
        }}

    def test_verified_source_and_stamps_are_written(self):
        with patch.object(prepare_helm_source, "download", return_value=self.payload) as fetch:
            prepare_helm_source.prepare(self.manifest, self.output)
        fetch.assert_called_once_with(self.manifest["helm"]["sourceArchive"]["url"])
        self.assertEqual((self.output / "helm.tar.gz").read_bytes(), self.payload)
        self.assertEqual((self.output / "version").read_text(), "3.22.0\n")
        self.assertEqual((self.output / "git-commit").read_text(), "a" * 40 + "\n")

    def test_bad_checksum_writes_nothing(self):
        with patch.object(prepare_helm_source, "download", return_value=b"unexpected archive"):
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                prepare_helm_source.prepare(self.manifest, self.output)
        self.assertFalse(self.output.exists())

    def test_invalid_pins_fail_before_download(self):
        variants = [
            ("version", "4.0.0"), ("version", "3.22.0; echo injected"),
            ("url", "https://example.invalid/helm.tar.gz"),
            ("gitCommit", "b" * 40),
            ("sha256", "not-a-hash"), ("gitCommit", "a" * 40 + "\necho injected"),
        ]
        for field, value in variants:
            with self.subTest(field=field), patch.object(prepare_helm_source, "download") as fetch:
                manifest = copy.deepcopy(self.manifest)
                target = manifest["helm"] if field == "version" else manifest["helm"]["sourceArchive"]
                target[field] = value
                with self.assertRaises(ValueError):
                    prepare_helm_source.prepare(manifest, self.output)
                fetch.assert_not_called()
                self.assertFalse(self.output.exists())

    def test_existing_destination_or_symlink_is_not_overwritten(self):
        target = self.output.parent / "existing"
        target.mkdir()
        (target / "keep").write_text("unchanged")
        self.output.symlink_to(target, target_is_directory=True)
        for destination in (target, self.output):
            with patch.object(prepare_helm_source, "download") as fetch:
                with self.assertRaises(ValueError):
                    prepare_helm_source.prepare(self.manifest, destination)
                fetch.assert_not_called()
        self.assertEqual((target / "keep").read_text(), "unchanged")

    def test_checked_in_source_pin_matches_the_embedded_commit(self):
        helm = json.loads(prepare_helm_source.MANIFEST.read_text())["helm"]
        self.assertEqual(helm["sourceArchive"]["url"],
                         f"https://github.com/helm/helm/archive/{helm['sourceArchive']['gitCommit']}.tar.gz")
        self.assertRegex(helm["sourceArchive"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(helm["sourceArchive"]["gitCommit"], r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
