# Energy Planner specification

This is the current product contract. The [historical design](docs/archive/specification-pre-1.0.md) is retained for provenance and does not describe current configuration. [Requirements evidence](docs/requirements-audit.md) maps detailed policies to code and tests.

## Scope and configuration

Energy Planner composes existing Home Assistant tariff, solar, household load, battery, EV and climate inputs into a plan. It uses deterministic planning by default and supports opt-in scheduled AI planning. It issues commands through mapped Home Assistant services. Shared chargers use tracked vehicle profiles. Separate named entries coordinate shared grid reservations and enforce exclusive actuator ownership.

Create a named entry, then use Configure to map inputs and policy. Planning evidence includes import/export tariff forecasts, an external PV forecast, gross instantaneous household consumption retained in Recorder, and battery SOC. Device controls need feedback and restoration inputs. Weather, measured PV, carbon intensity and AI explanation are optional.

EV planning uses the mapped vehicle target SOC, charging and connected state, and a direct charger switch or start/stop controls. Ready-by, earliest-start, opportunistic charging and daylight policy are settings. There are no writable Target SOC or Ready by entities. Legacy EV Smart Charging keys remain readable for migration compatibility.

## Planning and authority

The pure planner works with normalized snapshots. The executor rechecks current evidence before dispatch. Automatic control records operator intent, while Armed grants command authority. Control acquisition requires current evidence and fails closed when that evidence is missing, stale or uncertain. Upgrades retire the safety bypass and move entries that used it to Review. Automatic control can resume after normal preflight qualifies the entry and the operator arms it.

EV scheduling respects ready-by, target SOC, battery reserve and grid limits. Opt-in daylight preference requires complete slots within sunrise and sunset and does not outrank ready-by or manual controls. Unsolicited charging is compensated when automatic EV authority is active; expected planner feedback is not treated as manual interference.

HVAC commands respect comfort, occupancy and bounded manual overrides. Rollback preserves user supersession and restores only still-owned thermostat, zone and automation state. Enphase control uses verified mapped profiles, preserving the original profile across repeated acquisitions.

## Failure and persistence

New acquisitions require an acknowledged disk write of recovery evidence. Storage failures remain dirty and retryable. Write cancellation drains before another generation proceeds. Service timeout is uncertain acceptance; ownership cannot be discarded until feedback proves a safe result. Device dispatch has a 30-second deadline per call. Confirmation and compensation have their own bounded phases, so an entire transaction can take longer.

Reload stops admission and drains in-flight transactions. Startup may retain operator intent while recovery keeps authority disarmed. Unresolved ownership and reservations survive reload and deletion cleanup. Loaded plans are not permission to replay device commands.

## Learning and AI

Recorder training runs outside the event loop with bounded history, single-flight work, source/lifetime checks and retry backoff. Readiness depends on qualifying days, coverage and holdout quality, not only elapsed time.

Explain sends selected planner context to a configured Home Assistant AI Task provider. Scheduled AI uses the same provider by default and can use a separate one. Planner validates the provider's proposed schedules against local constraints before the executor checks live evidence and command authority. Provider failure leaves the existing safety checks in force. Planner stores bounded result metadata. Prompts and raw responses remain transient. [AI decision mode](docs/ai-decision-mode.md) describes the provider inputs, validation and dispatch requirements.

## Stable interface and acceptance

[Stable contracts](docs/stable-release.md) document services, entities, examples and upgrade policy. The [release checklist](docs/release-checklist.md) requires the full Docker gate, package installation checks, upgrade/restart evidence and representative operating cycles. HACS declares the minimum HA version; pyproject declares tested versions and tools, consumed through scripts/support_policy.py.
