#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Move the installed external plugins into the OpenClaw package, laid out as in OpenClaw's own image."""

import json
import os
from pathlib import Path
import shutil
import sys


def packages(modules):
    for entry in sorted(modules.iterdir()):
        if entry.name.startswith("@"):
            yield from sorted(entry.iterdir())
        elif entry.name == ".bin" or not entry.name.startswith("."):
            yield entry


def bundle(projects, openclaw):
    openclaw = Path(openclaw)
    bundled = []
    for project in sorted(Path(projects).iterdir()):
        if project.name.startswith("."):
            continue
        manifests = list(project.glob("node_modules/@openclaw/*/openclaw.plugin.json"))
        if len(manifests) != 1:
            raise ValueError(f"Expected exactly one plugin in {project.name}")
        plugin = json.loads(manifests[0].read_text())["id"]
        target = openclaw / "dist/extensions" / plugin
        if target.exists():
            raise ValueError(f"OpenClaw already includes the plugin {plugin}")

        # OpenClaw loads each .js file below dist as an ES module, which breaks CommonJS packages.
        # So only the plugin itself moves there. Its packages stay as npm placed them, outside of dist.
        modules = openclaw / "extensions" / plugin / "node_modules"
        modules.parent.mkdir(parents=True)
        shutil.move(project / "node_modules", modules)
        installed = modules / "@openclaw" / manifests[0].parent.name
        shutil.move(installed, target)
        own = installed / "node_modules"
        installed.mkdir()
        shutil.move(target / "node_modules", own)

        # The installer links the plugin to OpenClaw. Here Node.js finds OpenClaw above the plugin.
        (own / "openclaw").unlink()
        for source in (own, modules):
            for package in packages(source):
                link = target / "node_modules" / package.relative_to(source)
                if package != installed and not link.is_symlink():
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to(os.path.relpath(package, link.parent))
        bundled.append(plugin)
    return bundled


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: bundle-plugins.py PROJECTS_DIR OPENCLAW_PACKAGE_DIR")
    print("Bundled with OpenClaw:", " ".join(bundle(sys.argv[1], sys.argv[2])))
