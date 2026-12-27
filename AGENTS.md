# Repository Guidelines

## Project Structure & Module Organization
- `custom_components/ha_energy_planner/`: Home Assistant custom integration source.
  - `config_flow.py`: setup and options validation.
  - `coordinator.py`: planner refresh, Home Assistant state listeners, persistence orchestration.
  - `planner.py`: deterministic planning logic.
  - `executor.py`: active-mode safety gate and device action execution.
  - `*_adapter.py`: Home Assistant service adapters for Enphase, direct EV charger control, and Daikin.
- `tests/`: pytest coverage for planner logic, adapters, services, fixtures, and maintenance scripts.
- `tests/fixtures/`: replay, live-schema, and real-history validation fixtures.
- `scripts/`: Docker validation, smoke testing, replay, export, and quality-scale tools.
- `docs/requirements-audit.md`: requirement-by-requirement implementation evidence.

## Build, Test, and Development Commands
- Full local gate: `scripts/docker-validate.sh`
  - Runs compile checks, shell syntax checks, Dockerized pytest, replay fixtures, live-schema validation, real-history validation, Home Assistant `check_config`, and the Docker smoke test.
- Quality scale evidence: `docker run --rm -v "$PWD:/work" -w /work ghcr.io/home-assistant/home-assistant:stable python3 scripts/validate_quality_scale.py`
- Focused test example: `docker run --rm -v "$PWD:/work" -w /work ghcr.io/home-assistant/home-assistant:stable python3 -m pytest -q tests/test_planner.py`
- Cloud install: `scripts/ha-dev.sh build`; session startup: `scripts/ha-dev.sh start`.
  - Startup verifies versions/dependencies without running tests. See `docs/cloud-development.md`.
- Fast last-failure or targeted loop: `scripts/docker-pytest-fast.sh [pytest path or node ID]`
  - Reuses the development container created by the install/start commands.
- Real evidence bundle, optional for operator validation: `scripts/export-real-validation-bundle.sh`

## Coding Style & Naming Conventions
- Python 3.14+, 4-space indentation, typed functions where practical.
- Keep Home Assistant I/O async and fail closed on service/network errors.
- Use `snake_case` modules/functions and `UPPER_SNAKE_CASE` constants.
- Avoid logging or persisting secrets, tokens, raw prompts, raw AI output, addresses, or unnecessary location history.

## Testing Guidelines
- Add tests beside the behavior being changed; use deterministic fakes for Home Assistant, service calls, Recorder, and network boundaries.
- Add replay/live-schema/history fixtures when behavior depends on external payload shape.
- Run `scripts/docker-validate.sh` before considering a change complete.
- Keep tests independent of a real Home Assistant instance or real vendor credentials.

## Quality Scale Expectations
- The manifest claims `platinum`; keep `quality_scale.yaml` evidence current when behavior or docs change.
- Any new integration surface should have code references, tests, docs where relevant, and Docker validation coverage.
- Do not weaken the full validation gate to satisfy a narrower change.

## Commit & Pull Request Guidelines
- Commits should be concise and imperative.
- PRs should include purpose, risk, validation commands, and links to relevant issues/spec sections.
- Update `README.md` only when the user explicitly requests README changes. Put other documentation updates in the relevant `docs/` files.
- Update `docs/requirements-audit.md` and `quality_scale.yaml` when user-facing behavior, validation evidence, or quality-scale claims change.

## Daikin mixed zones
- The AI scheduler can request only listed whole-system operations. Keep estimated power separate from measured model readiness.
- For unpaired mixed-zone tariff preparation, preserve existing airflow. Never infer switch pairs, wake closed zones or use an off thermostat's displayed target as a rollback baseline. Save only active same-mode thermostat targets before dispatch.
- Preserve explicit zone intent, installer airflow rules, manual supersession, dwell and restoration checks. Test both visible and hidden off-zone targets, mid-command changes and rollback. A scheduled action alone does not verify execution.

## Development and review procedure
- Read CONTRIBUTING.md and docs/planning-and-control.md before cross-cutting work. Use the repository Docker environment. Check the active worktree mount before reusing a container.
- Use the focused loop above during development. Run scripts/docker-validate.sh without skip flags on the final revision. This includes Ruff, scripts/docker-mypy.sh and coverage. Reuse evidence for unchanged inputs.
- Maintain 100% statement and branch coverage. Test actual service arguments, failure paths, cancellation, restart, rollback, diagnostics redaction and task cleanup. Separate simulated outcomes from observed device execution.
- Prefer Home Assistant or standard library dependencies. Keep exceptions narrow and logging lazy. Use ConfigEntryNotReady for transient setup failures and ConfigEntryAuthFailed for invalid credentials when reauthentication applies.
- Synchronise strings.json and every locale including en, en-AU and en-GB. Test placeholders and affected consumers.
- Change CHANGELOG.md only alongside a release manifest bump. Review every merged change since the last release for user impact and migration notes.
- Fetch the base, inspect git status and divergence, preserve unrelated work and stage only scoped files. Use feature/, bugfix/ or docs/ branches. Review the staged diff before committing.
- Before publishing, check for an existing PR by head and base. Create or update it using the template and a body file. Include exact commands or linked evidence and disclose skipped, failed or pending checks.
- Verify the published head, base, checks and review feedback. Keep unresolved blockers visible and issues open until verified release delivery.
