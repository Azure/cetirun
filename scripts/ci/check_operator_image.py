#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Verify Go toolchain metadata in the binaries shipped by the Operator image."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


BINARIES = {
    "/manager": "manager",
    "/skill-marketplace": "skill-marketplace",
    "/telemetry": "telemetry",
    "/usr/local/share/cetirun/cetiadmin/bin/helm": "helm",
}
TOOLCHAIN_RE = re.compile(
    r"(?m)^FROM\s+(?:--platform=\S+\s+)?(\S+@sha256:[0-9a-f]{64})\s+AS go-toolchain\s*$"
)


def command(args, *, capture=False):
    return subprocess.run(
        args, check=True, text=True,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def toolchain_image(dockerfile="app/cetirun-operator/Dockerfile"):
    text = Path(dockerfile).read_text(encoding="utf-8")
    match = TOOLCHAIN_RE.search(text)
    if not match:
        raise ValueError("Operator Dockerfile has no digest-pinned go-toolchain stage")
    return match.group(1)


def helm_build_metadata(tools_file="scripts/ci/tools.json"):
    helm = json.loads(Path(tools_file).read_text(encoding="utf-8"))["helm"]
    source = helm.get("sourceArchive", {})
    return helm["version"], source["gitCommit"]


def go_version(path, *, docker="docker", go_image):
    output = command([
        docker, "run", "--rm", "--network=none", "--read-only",
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--user", f"{os.getuid()}:{os.getgid()}",
        "--env", "GOTOOLCHAIN=local", "--entrypoint", "go",
        "-v", f"{path.parent}:/inspect:ro", go_image,
        "version", "-m", f"/inspect/{path.name}",
    ], capture=True)
    match = re.search(r"(?m)^\S+: (go\d+\.\d+(?:\.\d+)?)\s*$", output)
    if not match:
        raise ValueError(f"cannot determine Go version from {path}")
    return match.group(1)


def check(image, expected, *, docker="docker", go_image=None, helm_smoke=False):
    if not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        raise ValueError(f"invalid expected Go version: {expected}")
    if go_image is None:
        go_image = toolchain_image()
    if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", go_image):
        raise ValueError("Go inspector image must be digest-pinned")
    image_id = command([docker, "image", "inspect", "--format={{.Id}}", image], capture=True).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError(f"docker inspect returned an invalid image ID for {image}")
    try:
        command([docker, "image", "inspect", go_image], capture=True)
    except subprocess.CalledProcessError:
        command([docker, "pull", go_image])
        command([docker, "image", "inspect", go_image], capture=True)
    with tempfile.TemporaryDirectory(prefix="cetirun-operator-image-") as temp:
        container = command([docker, "create", image_id], capture=True).strip()
        if not container:
            raise ValueError("docker create returned no container ID")
        try:
            for source, name in BINARIES.items():
                destination = Path(temp) / name
                command([docker, "cp", f"{container}:{source}", str(destination)])
                actual = go_version(destination, docker=docker, go_image=go_image)
                if actual != "go" + expected:
                    raise ValueError(
                        f"{source} in {image} was built with {actual}; expected go{expected}"
                    )
            if helm_smoke:
                helm_version, helm_commit = helm_build_metadata()
                output = command([
                    docker, "run", "--rm", "--network=none", "--read-only",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges",
                    "--entrypoint", "/usr/local/share/cetirun/cetiadmin/bin/helm",
                    image_id, "version", "--template",
                    "{{.Version}} {{.GitCommit}} {{.GitTreeState}} {{.GoVersion}}",
                ], capture=True).strip()
                expected_smoke = f"v{helm_version} {helm_commit} clean go{expected}"
                if output != expected_smoke:
                    raise ValueError(
                        f"packaged Helm metadata mismatch: got {output!r}, expected {expected_smoke!r}"
                    )
        finally:
            subprocess.run([docker, "rm", "-f", container], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--go-version-file", default=".go-version")
    parser.add_argument("--docker", default="docker")
    parser.add_argument("--go-image",
                        help="digest-pinned Go image used only for go version -m")
    parser.add_argument("--helm-smoke", action="store_true",
                        help="run the packaged Helm version command with network and privilege restrictions")
    args = parser.parse_args(argv)
    expected = Path(args.go_version_file).read_text(encoding="utf-8").strip()
    check(args.image, expected, docker=args.docker, go_image=args.go_image,
          helm_smoke=args.helm_smoke)
    print(f"Verified Operator binaries in {args.image} use Go {expected}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
