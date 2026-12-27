from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "select_ci_checks.py"
    spec = importlib.util.spec_from_file_location("select_ci_checks", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_component_changes_run_every_repository_check() -> None:
    module = _module()

    assert module.select_checks(["custom_components/ha_energy_planner/planner.py"]) == module.CheckSelection(
        pytest=True,
        quality_scale=True,
        validation_extras=True,
    )


def test_docs_changes_only_run_quality_scale() -> None:
    module = _module()

    assert module.select_checks(["docs/requirements-audit.md"]) == module.CheckSelection(
        pytest=False,
        quality_scale=True,
        validation_extras=False,
    )


def test_smoke_script_changes_only_run_validation_extras() -> None:
    module = _module()

    assert module.select_checks(["scripts/docker-ha-smoke.sh"]) == module.CheckSelection(
        pytest=False,
        quality_scale=False,
        validation_extras=True,
    )


@pytest.mark.parametrize(
    "path",
    [
        "scripts/ha-dev.sh",
        "scripts/docker-pytest-fast.sh",
        "Dockerfile.dev",
        ".dockerignore",
        "docker-compose.yml",
    ],
)
def test_dev_environment_changes_run_lifecycle_tests_and_validation(path: str) -> None:
    selection = _module().select_checks([path])
    assert selection.pytest
    assert selection.validation_extras


def test_mypy_runner_changes_run_dedicated_quality_checks() -> None:
    module = _module()

    assert module.select_checks(["scripts/docker-mypy.sh"]) == module.CheckSelection(
        pytest=False,
        quality_scale=True,
        validation_extras=True,
    )


def test_test_changes_run_pytest_and_validation() -> None:
    module = _module()

    assert module.select_checks(["tests/test_planner.py"]) == module.CheckSelection(
        pytest=True,
        quality_scale=False,
        validation_extras=True,
    )


def test_renamed_integration_file_keeps_source_and_destination_impact() -> None:
    module = _module()

    assert module.select_checks(["custom_components/ha_energy_planner/old.py", "docs/old.md"]) == module.CheckSelection(
        pytest=True,
        quality_scale=True,
        validation_extras=True,
    )


def test_dedicated_workflow_changes_do_not_expand_tests_workflow() -> None:
    module = _module()

    assert module.select_checks([".github/workflows/codespell.yml"]) == module.CheckSelection(
        pytest=False,
        quality_scale=False,
        validation_extras=False,
    )


def test_tests_workflow_and_unclassified_paths_fail_safe() -> None:
    module = _module()
    dedicated_all_checks = module.CheckSelection(True, True, True)
    fallback_all_checks = module.CheckSelection(True, True, True)

    assert module.select_checks([".github/workflows/tests.yml"]) == dedicated_all_checks
    assert module.select_checks(["pyproject.toml"]) == dedicated_all_checks
    assert module.select_checks([".github/workflows/coverage-reporting.yml"]) == module.CheckSelection(
        False, False, False
    )
    assert module.select_checks(["codecov.yml"]) == fallback_all_checks
    assert module.select_checks(["new-trigger-path.cfg"]) == fallback_all_checks
    assert module.select_checks([], force_all=True) == fallback_all_checks


def test_test_tool_bootstrap_changes_run_all_dependent_checks() -> None:
    module = _module()
    for path in ("hacs.json", "scripts/install-test-dependencies.sh", "tests/requirements.txt"):
        assert module.select_checks([path]) == module.CheckSelection(True, True, True)


@pytest.mark.parametrize(
    "changed, expected",
    [
        ({"version": "2"}, True),
        ({"version": "2", "requirements": ["extra"]}, False),
        ({"version": " "}, False),
        ({}, False),
    ],
)
def test_version_only(monkeypatch, changed, expected):
    import json

    module = _module()
    replies = iter(["base", '{"version":"1"}', json.dumps(changed)])
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: next(replies))
    assert module.only_version([module.MANIFEST], "base", "head") is expected
    assert not module.only_version([module.MANIFEST, "planner.py"], "base", "head")


@pytest.mark.parametrize(
    "paths,full",
    [
        (["CHANGELOG.md", "CONTRIBUTING.md"], False),
        (["translations/en.json"], False),
        (["translations/en.json", "planner.py"], True),
    ],
)
def test_pr_outputs(monkeypatch, tmp_path, capsys, paths, full):
    module = _module()
    changed = tmp_path / "paths"
    changed.write_text("\n".join(path if path.endswith(".md") else module.COMPONENT + path for path in paths))
    monkeypatch.setattr(sys, "argv", ["select", "--paths-file", str(changed)])
    module.main()
    output = capsys.readouterr().out.splitlines()
    assert f"pytest={str(full).lower()}" in output
    assert f"locales={str(len(paths) == 1).lower()}" in output


def test_version_bump_with_boolean_to_number_change_requires_full_checks(monkeypatch):
    module = _module()
    replies = iter(["base", '{"version":"1","config_flow":true}', '{"version":"2","config_flow":1}'])
    monkeypatch.setattr(module.subprocess, "check_output", lambda *a, **kw: next(replies))
    assert not module.only_version([module.MANIFEST], "base", "head")
