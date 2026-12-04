#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.
"""Scan an already-built local component image; fetch Trivy/its DB, never build or push."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

from validate import run


# Reuse the scanner/digest already used by docker-build-validate.yml.
TRIVY = (
    "mcr.microsoft.com/oss/v2/aquasecurity/trivy:v0.68.2"
    "@sha256:493766e398dcdb680b4084ba396139c495466f4229698b5da7be79d61fa5f5b3"
)
IMAGES = (
    "cetirun-memory-context:validation",
    "cetirun-operator:validation",
    "cetirun-terminal:validation",
    "cetirun-portal:validation",
    "cetirun-agent-broker:validation",
)
BLOCKED_VULNERABILITY_IDS = {"GO-2026-6809", "CVE-2026-111943"}


def parse_report(output, image):
    """Apply both the targeted Go-CVE gate and the existing fixable policy."""
    if not isinstance(output, str) or not output.strip():
        raise ValueError(f"{image}: vulnerability scanner returned no JSON report")
    try:
        report = json.loads(output)
    except json.JSONDecodeError as error:
        raise ValueError(f"{image}: vulnerability scanner returned invalid JSON: {error}") from error
    if not isinstance(report, dict) or not isinstance(report.get("Results"), list):
        raise ValueError(f"{image}: vulnerability scanner returned an invalid report shape")
    findings = []
    for result in report["Results"]:
        if not isinstance(result, dict):
            raise ValueError(f"{image}: vulnerability scanner returned an invalid result")
        vulnerabilities = result.get("Vulnerabilities", [])
        if vulnerabilities is None:
            continue
        if not isinstance(vulnerabilities, list):
            raise ValueError(f"{image}: vulnerability scanner returned invalid vulnerabilities")
        for vulnerability in vulnerabilities:
            if not isinstance(vulnerability, dict):
                raise ValueError(f"{image}: vulnerability scanner returned an invalid vulnerability")
            vulnerability_id = vulnerability.get("VulnerabilityID")
            aliases = vulnerability.get("Aliases", vulnerability.get("Alias", []))
            if (not isinstance(vulnerability_id, str) or not vulnerability_id
                    or not isinstance(aliases, list)
                    or not all(isinstance(alias, str) for alias in aliases)):
                raise ValueError(f"{image}: vulnerability scanner returned malformed vulnerability identifiers")
            identifiers = {vulnerability_id, *aliases}
            severity = vulnerability.get("Severity")
            fixed = vulnerability.get("FixedVersion", "")
            if (not isinstance(severity, str)
                    or severity not in {"UNKNOWN", "LOW", "MEDIUM", "HIGH", "CRITICAL"}
                    or not isinstance(fixed, str)):
                raise ValueError(f"{image}: vulnerability scanner returned malformed severity or fixed version")
            if (identifiers & BLOCKED_VULNERABILITY_IDS
                    or (severity in {"HIGH", "CRITICAL"} and fixed)):
                findings.append(
                    f"{vulnerability_id} [{severity}] target={result.get('Target', 'unknown')} "
                    f"package={vulnerability.get('PkgName', 'unknown')} "
                    f"installed={vulnerability.get('InstalledVersion', 'unknown')} "
                    f"fixed={fixed or 'unknown'}"
                )
    if findings:
        raise ValueError(f"{image} failed vulnerability policy:\n" + "\n".join(findings))


def scan(image, remote=False):
    """Scan all vulnerabilities once and enforce both security policies."""
    source = ["--image-src", "remote"] if remote else []
    socket = [] if remote else ["-v", "/var/run/docker.sock:/var/run/docker.sock"]
    output = run(
        [
            "docker", "run", "--rm", *socket, TRIVY, "image", *source,
            "--scanners", "vuln", "--format", "json", "--exit-code", "0", image,
        ],
        Path.cwd(), capture=True,
    )
    parse_report(output, image)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True,
                        help="local image reference (component validation tags or a staged image)")
    args = parser.parse_args(argv)
    try:
        # Validate the local build before any scanner image/DB download.
        run(["docker", "image", "inspect", args.image], Path.cwd(), capture=True)
        scan(args.image)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
