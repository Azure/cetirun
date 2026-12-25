# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


CHART = Path(__file__).resolve().parents[2] / "app/cetirun-chart"
SCRIPT = CHART / "agents/openclaw/bundle-plugins.py"
SPEC = importlib.util.spec_from_file_location("bundle_plugins", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class BundlePluginsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.openclaw = self.root / "lib/node_modules/openclaw"
        self.extensions = self.openclaw / "dist/extensions"
        self.projects = self.root / "state/npm/projects"
        self.package(self.openclaw, "openclaw", "2026.9.6")
        self.package(self.extensions / "telegram", "@openclaw/telegram", "2026.9.6")
        # The installer leaves this directory next to the projects.
        (self.projects / ".openclaw-install-backups").mkdir(parents=True)

    def package(self, directory, name, version, source=None):
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(json.dumps(
            {"name": name, "version": version, "type": "module", "exports": "./index.js"}))
        (directory / "index.js").write_text(source or f"export default '{name}@{version}';\n")

    def plugin(self, name, plugin_id, source=None, shared=(), own=()):
        """Create a project as OpenClaw's managed installer leaves it."""
        modules = self.projects / f"openclaw-{name}-0123456789/node_modules"
        plugin = modules / "@openclaw" / name
        self.package(plugin, f"@openclaw/{name}", "2026.9.6", source)
        (plugin / "openclaw.plugin.json").write_text(json.dumps({"id": plugin_id}))
        for parent, packages in ((modules, shared), (plugin / "node_modules", own)):
            for package, version, *content in packages:
                self.package(parent / package, package, version, *content)
        (plugin / "node_modules").mkdir(exist_ok=True)
        (plugin / "node_modules/openclaw").symlink_to(self.openclaw, target_is_directory=True)
        (modules / ".package-lock.json").write_text("{}")
        (modules / ".bin").mkdir()
        return plugin

    def bundle(self):
        return MODULE.bundle(self.projects, self.openclaw)

    def test_plugins_join_the_package_and_their_dependencies_stay_outside_of_dist(self):
        self.plugin("search-plugin", "search")
        self.plugin("chat", "chat", shared=[("helper", "2.9.1"), ("@scope/shared", "1.0.0")], own=[("helper", "2.8.1")])
        self.assertEqual(self.bundle(), ["chat", "search"])
        self.assertEqual({path.name for path in self.extensions.iterdir()}, {"chat", "search", "telegram"})
        self.assertEqual({path.name for path in (self.extensions / "chat").iterdir()},
                         {"index.js", "node_modules", "openclaw.plugin.json", "package.json"})
        modules = self.extensions / "chat/node_modules"
        links = [modules / name for name in (".bin", "helper", "@scope/shared")]
        self.assertEqual({path for path in modules.rglob("*") if path.is_symlink()}, set(links))
        for link in links:
            self.assertTrue(link.resolve(strict=True).is_relative_to(self.openclaw / "extensions/chat/node_modules"))

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_a_bundled_plugin_still_resolves_its_imports(self):
        source = "".join(f"import {name} from '{package}';\n" for name, package in
                         (("host", "openclaw"), ("helper", "helper"), ("shared", "@scope/shared")))
        source += "console.log(host, helper, shared);\n"
        shared = "import helper from 'helper';\nexport default `@scope/shared with ${helper}`;\n"
        installed = self.plugin("chat", "chat", source, own=[("helper", "2.8.1")],
                                shared=[("helper", "3.0.0"), ("@scope/shared", "1.0.0", shared)])
        expected = subprocess.run(["node", installed / "index.js"], capture_output=True, text=True, check=True).stdout
        self.assertEqual(expected, "openclaw@2026.9.6 helper@2.8.1 @scope/shared with helper@3.0.0\n")
        self.bundle()
        bundled = subprocess.run(["node", self.extensions / "chat/index.js"], capture_output=True, text=True, check=True)
        self.assertEqual(bundled.stdout, expected)

    def test_unclear_inputs_are_rejected(self):
        self.plugin("telegram", "telegram")
        with self.assertRaisesRegex(ValueError, "OpenClaw already includes the plugin telegram"):
            self.bundle()
        shutil.rmtree(self.projects / "openclaw-telegram-0123456789")
        (self.projects / "openclaw-empty-0123456789/node_modules").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "exactly one plugin in openclaw-empty"):
            self.bundle()


if __name__ == "__main__":
    unittest.main()
