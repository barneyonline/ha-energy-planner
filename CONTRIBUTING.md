# Contributing to Energy Planner

Follow the [Home Assistant code of conduct](https://www.home-assistant.io/code_of_conduct/).
Use the bug or feature form in GitHub Issues. Discuss substantial changes before
implementation. Reviews, reproductions, translations and synthetic fixtures are welcome.

## Report a problem

Include Planner and Home Assistant versions, operating mode, expected and observed
behaviour, timing with time zone, and steps to reproduce. From Settings → Devices &
services, open Energy Planner and download diagnostics from the entry menu. Review
the file and any debug logs before sharing. Remove credentials, coordinates,
addresses, personal schedules, tariff account details, raw AI prompts and responses.
Never attach a configuration directory or an unreviewed history export.

## Develop in Docker

Fork and clone, then branch from current main using feature/, bugfix/ or docs/.
Use Python 3.14-compatible syntax and the repository Docker tooling.
See [cloud development](docs/cloud-development.md) for managed sessions.

```sh
scripts/ha-dev.sh build
scripts/ha-dev.sh start
scripts/docker-pytest-fast.sh tests/test_planner.py
scripts/docker-validate.sh
```

Reuse the running development container for focused checks. Confirm its mount
points at this checkout when switching worktrees. Startup checks dependencies.
The last command is the required full gate, including Ruff, strict mypy, quality
evidence, branch coverage, fixture replay, configuration and packaged runtime
checks. Keep 100% statement and branch coverage. Never set skip flags for acceptance.
Use disposable configuration for manual UI checks and leave active control disabled.

Keep the minimum in hacs.json aligned with the support policy in pyproject.toml
and Docker defaults. Update test requirements and tool pins deliberately, rebuild
and exercise the compatibility matrix. Avoid freezing transitive Core dependencies.
Keep [warning exceptions](docs/validation-warnings.md) narrowly scoped.

## Planning and physical controls

Read [planning and control](docs/planning-and-control.md), [AI boundaries](docs/ai-decision-mode.md)
and [restoration](docs/hvac-restoration-recovery.md). Keep async Home Assistant I/O
outside deterministic planning. Use typed helpers, lazy logging and narrow exception
handling. Test equal inputs producing equal decisions. AI may only choose listed
operations. Preserve executor checks, explicit intent, dwell, command ownership,
manual overrides and safe rollback. Fail closed on missing evidence or failed I/O.

Use deterministic service, Recorder and network fakes. Add sanitised replay,
live-schema or history fixtures for changed external payloads and decision paths.
Assert calls, readback, cancellation and recovery. Unload entries and verify owned
tasks and timers stop. Test diagnostics redaction. Never use live credentials in CI.
Report simulated results separately from device observations. A scheduled operation
or successful service call alone cannot demonstrate physical execution.

## Review and release

Mirror user-facing changes from strings.json to en, en-AU and en-GB with matching
keys and placeholders. Test affected consumers. Keep docs/requirements-audit.md
and quality_scale.yaml current for changed behaviour or evidence.

CI selects checks from changed paths. Inspect Repository checks and separate
validation and reporting jobs. Submit a focused PR using the template. Include
exact commands, results, limitations, user impact, migration steps and rollback.
Keep related issues open through verified release delivery.

Only edit CHANGELOG.md with the manifest release bump. At release time, review
all merged PRs and commits since the previous release against the changelog,
including fixes, breaking changes and migration instructions. Follow the
[release checklist](docs/release-checklist.md) and [stable release process](docs/stable-release.md).
