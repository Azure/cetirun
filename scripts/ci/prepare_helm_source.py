#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Download the checksum-pinned Helm source and version stamps for image builds."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

from install_tools import MANIFEST, check_destination, download


def prepare(manifest, destination):
    helm = manifest["helm"]
    version = helm["version"]
    source = helm["sourceArchive"]
    if not isinstance(version, str) or not re.fullmatch(r"3\.\d+\.\d+", version):
        raise ValueError("Helm source must pin an exact Helm 3 release")
    for field, length in (("sha256", 64), ("gitCommit", 40)):
        value = source[field]
        if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
            raise ValueError(f"Invalid Helm source {field}")
    url = f"https://github.com/helm/helm/archive/{source['gitCommit']}.tar.gz"
    if source["url"] != url:
        raise ValueError("Helm source archive must match the pinned commit")
    check_destination(destination)
    if destination.exists():
        raise ValueError("Helm source output directory must not already exist")

    payload = download(url)
    if hashlib.sha256(payload).hexdigest() != source["sha256"]:
        raise ValueError("Helm source archive SHA256 mismatch")
    # No archive content or shell-generated metadata is trusted before the check.
    check_destination(destination)
    destination.mkdir(parents=True)
    (destination / "helm.tar.gz").write_bytes(payload)
    (destination / "version").write_text(version + "\n")
    (destination / "git-commit").write_text(source["gitCommit"] + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        prepare(json.loads(MANIFEST.read_text()), args.output_dir.absolute())
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
