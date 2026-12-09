# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Guard pinned Hermes profile import so WAL SQLite stores convert or abort before NFS activation."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path


EXPECTED_SHA256 = "9d3879d8bba807f03249b82595e8082116613c5e205cb902c67a825bece22e46"
REPLACEMENTS = (
    (
        "        for child in final_source.iterdir():\n"
        "            if child.name in PM_RUNTIME_ROOT_DIRS:\n"
        "                if child.is_dir():\n"
        "                    shutil.rmtree(child)\n"
        "                else:\n"
        "                    child.unlink()\n"
        "        shutil.move(str(final_source), str(profile_dir))\n",
        "        for child in final_source.iterdir():\n"
        "            if child.name in PM_RUNTIME_ROOT_DIRS:\n"
        "                if child.is_dir():\n"
        "                    shutil.rmtree(child)\n"
        "                else:\n"
        "                    child.unlink()\n"
        "        from cetirun_compat.nfs_profile_import import prepare_imported_profile_for_nfs\n"
        "        prepare_imported_profile_for_nfs(final_source)\n"
        "        shutil.move(str(final_source), str(profile_dir))\n",
    ),
)


def prepare_patch(source: bytes | str) -> str:
    if isinstance(source, bytes):
        source = source.decode("utf-8")
    original = source
    for before, after in reversed(REPLACEMENTS):
        if after in original:
            original = original.replace(after, before, 1)
    if hashlib.sha256(original.encode("utf-8")).hexdigest() != EXPECTED_SHA256:
        raise ValueError("Unsupported Hermes profiles source; review the pinned integration")
    updated = original
    for before, after in REPLACEMENTS:
        if updated.count(before) != 1:
            raise ValueError("Hermes profile import integration point changed")
        updated = updated.replace(before, after, 1)
    return updated


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = args.root / "hermes_cli/profiles.py"
    try:
        updated = prepare_patch(target.read_bytes())
        if not args.check:
            target.write_text(updated, encoding="utf-8")
    except (OSError, ValueError) as error:
        parser.exit(1, str(error) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
