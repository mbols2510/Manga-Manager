#!/usr/bin/env python3
"""Builds a GitHub dependency-submission snapshot from the hashed lock files and prints it as JSON.

GitHub's dependency graph reads requirements.txt but not requirements.lock / requirements-dev.lock, so the transitive
packages that the image really installs were invisible to Dependabot alerts. The workflow dependency-submission.yml
posts this snapshot (POST /repos/{repo}/dependency-graph/snapshots) so they are scanned too.

Usage: submit_dependencies.py <sha> <ref>   (reads the lock files from the current directory)
Standard library only: the workflow runs it with the runner's own Python.
"""
import json
import re
import sys
from datetime import datetime, timezone

# manifest name -> (file, scope)
LOCKS = {
    "requirements.lock": ("requirements.lock", "runtime"),
    "requirements-dev.lock": ("requirements-dev.lock", "development"),
}
PACKAGE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.\-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")
# a package that a requirements*.txt asks for itself, not one pulled in by another package
DIRECT = re.compile(r"^#\s*(?:via\s+)?-r\s+requirements(?:-dev)?\.txt\b")


def purl(name: str, version: str) -> str:
    return f"pkg:pypi/{re.sub(r'[_.]+', '-', name).lower()}@{version}"


def parse(path: str, scope: str) -> dict:
    resolved: dict = {}
    current = None
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        match = PACKAGE.match(line)
        if match:
            name, version = match.groups()
            current = {"package_url": purl(name, version), "relationship": "indirect", "scope": scope}
            resolved[f"{name.lower()}@{version}"] = current
        elif current is not None and DIRECT.match(line.strip()):
            current["relationship"] = "direct"
    return resolved


def main() -> None:
    sha, ref = sys.argv[1], sys.argv[2]
    manifests = {}
    for name, (path, scope) in LOCKS.items():
        resolved = parse(path, scope)
        if not resolved:
            sys.exit(f"{path}: no packages found, refusing to submit an empty manifest")
        manifests[name] = {"name": name, "file": {"source_location": path}, "resolved": resolved}
    json.dump(
        {
            "version": 0,
            "sha": sha,
            "ref": ref,
            "job": {"correlator": "dependency-submission-lock-files", "id": "lock-files"},
            "detector": {
                "name": "manga-manager-lock-files",
                "version": "1.0.0",
                "url": "https://github.com/mbols2510/Manga-Manager/blob/main/.github/scripts/submit_dependencies.py",
            },
            "scanned": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "manifests": manifests,
        },
        sys.stdout,
        indent=1,
    )


if __name__ == "__main__":
    main()
