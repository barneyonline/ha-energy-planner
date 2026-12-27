#!/usr/bin/env python3
"""Select expensive CI checks from the files changed by a pull request."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path


@dataclass(frozen=True)
class CheckSelection:
    """Expensive checks required for one change set."""

    pytest: bool
    quality_scale: bool
    validation_extras: bool


_ALL_CHECKS = {
    "hacs.json",
    "Dockerfile.dev",
    ".dockerignore",
    "docker-compose.yml",
    ".github/workflows/tests.yml",
    "pyproject.toml",
    "scripts/install-test-dependencies.sh",
    "tests/requirements.txt",
}

_PYTEST_PATTERNS = (
    "custom_components/ha_energy_planner/**",
    "tests/**",
    "scripts/*.py",
    "scripts/**/*.py",
    "scripts/docker-validate.sh",
    "scripts/ha-dev.sh",
    "scripts/docker-pytest-fast.sh",
)

_QUALITY_SCALE_PATTERNS = (
    "custom_components/ha_energy_planner/**",
    "tests/scripts/test_validate_quality_scale.py",
    "tests/test_manifest.py",
    "docs/**",
    "README.md",
    "ha-energy-planner-spec.md",
    "hacs.json",
    "quality_scale.yaml",
    "scripts/validate_quality_scale.py",
    "scripts/docker-mypy.sh",
    "scripts/docker-validate.sh",
    "pyproject.toml",
    "scripts/install-test-dependencies.sh",
    "tests/requirements.txt",
    ".github/workflows/quality-scale.yml",
    ".github/workflows/tests.yml",
)


_VALIDATION_PATTERNS = (
    "custom_components/ha_energy_planner/**",
    "tests/**",
    "scripts/**",
)

_WORKFLOW_ONLY_PATHS = {
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    ".github/workflows/codespell.yml",
    ".github/workflows/hassfest.yml",
    ".github/workflows/quality-scale.yml",
    ".github/workflows/release-assets.yml",
    ".github/workflows/release-candidate.yml",
    ".github/workflows/coverage-reporting.yml",
    ".github/workflows/validate.yaml",
}


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def select_checks(paths: list[str], *, force_all: bool = False) -> CheckSelection:
    """Return the checks needed for normalized repository-relative paths."""
    normalized = {path.strip().removeprefix("./") for path in paths if path.strip()}
    if force_all:
        return CheckSelection(True, True, True)
    if normalized & _ALL_CHECKS:
        return CheckSelection(True, True, True)

    pytest = any(_matches(path, _PYTEST_PATTERNS) for path in normalized)
    quality_scale = any(_matches(path, _QUALITY_SCALE_PATTERNS) for path in normalized)
    validation_extras = any(_matches(path, _VALIDATION_PATTERNS) for path in normalized)

    recognized = {
        path
        for path in normalized
        if _matches(path, _PYTEST_PATTERNS + _QUALITY_SCALE_PATTERNS + _VALIDATION_PATTERNS)
        or path in _WORKFLOW_ONLY_PATHS
    }
    if normalized - recognized:
        # A new path added to the workflow trigger must fail safe until its
        # impact is deliberately classified here.
        return CheckSelection(True, True, True)
    return CheckSelection(pytest, quality_scale, validation_extras)


COMPONENT = "custom_components/ha_energy_planner/"
MANIFEST = COMPONENT + "manifest.json"


def only_version(paths: list[str], base: str | None, head: str | None) -> bool:
    """Compare the entire manifest against the PR merge base before narrowing checks."""
    if not base or not head or MANIFEST not in paths or set(paths) - {MANIFEST, "CHANGELOG.md"}:
        return False
    try:
        ancestor = subprocess.check_output(["git", "merge-base", base, head], text=True).strip()
        before, after = [
            json.loads(subprocess.check_output(["git", "show", f"{ref}:{MANIFEST}"])) for ref in (ancestor, head)
        ]
        if not isinstance(before, dict) or not isinstance(after, dict):
            return False
        old, new = before.pop("version"), after.pop("version")
        return (
            all(isinstance(v, str) and v.strip() for v in (old, new))
            and old != new
            and json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
        )
    except (KeyError, ValueError, subprocess.CalledProcessError):
        return False


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base")
    parser.add_argument("--head")
    parser.add_argument("--paths-file", type=Path)
    parser.add_argument("--all", action="store_true", dest="force_all")
    return parser.parse_args()


def main() -> int:
    """Print values in GitHub Actions output format."""
    args = _parse_args()
    paths = [] if args.paths_file is None else args.paths_file.read_text(encoding="utf-8").splitlines()
    selection = select_checks(paths, force_all=args.force_all)
    locales = bool(paths) and all(fnmatchcase(path, COMPONENT + "translations/*.json") for path in paths)
    version_only = only_version(paths, args.base, args.head)
    if not args.force_all and (locales or version_only):
        selection = CheckSelection(False, True, False)
    integration = (
        args.force_all
        or selection.pytest
        or any(
            path.startswith(COMPONENT)
            or path
            in {
                "README.md",
                "quality_scale.yaml",
                "hacs.json",
                ".github/Dockerfile.hacs",
                ".github/workflows/hassfest.yml",
                ".github/workflows/validate.yaml",
            }
            for path in paths
        )
    )
    print(f"integration={str(integration).lower()}")
    print(f"locales={str(locales).lower()}")
    print(f"version_only={str(version_only).lower()}")
    print(f"pytest={str(selection.pytest).lower()}")
    print(f"quality_scale={str(selection.quality_scale).lower()}")
    print(f"validation_extras={str(selection.validation_extras).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
