# Requirements Audit

## Shared charger startup

The coordinator waits for the Enphase mode sensor, selector and mapped update status independently of Core startup and vehicle identification. The exception ends once feedback arrives, even if the vehicle identity stays the same. Only a confirmed Manual baseline can survive missing mode feedback. Commands still require matching vehicle and live charger feedback. Unplugs, swaps and driver mode changes retain their protections. See `tests/test_vehicles.py::test_late_enphase_startup_after_core_running` and `tests/test_native_mode.py`.

## Home Assistant 2026.12 and 2027.1 compatibility

- `durable_storage.py` translates write and serialization failures before Core can
  log or propagate them. `tests/test_storage_runtime.py` checks dispatch blocking,
  retries, shutdown writes, cancellation and recovery after restart.
- `tests/test_vehicle_options_runtime.py` checks both Core versions' disabled and
  pending migration behavior. Current entries exercise add, edit and removal.
  `tests/test_conditional_ev_options_runtime.py` checks settings and retries.
- See [validation warnings](validation-warnings.md) for the upstream ACME import
  warning and `tests/scripts/test_smoke_warnings.py` for near misses.
- On Home Assistant 2027.1 and later, diagnostics exports redact repair reasons
  that can include battery schedule times. The Repairs UI retains the full reason.
  See `diagnostics.py` and `tests/test_diagnostics.py`.

Release preparation: 1.4.0, 2026-10-18.

The integration self-assesses at Platinum against the current Home Assistant
quality-scale catalog. All integration modules are checked with strict mypy against the
pinned Home Assistant type surface, including typed `ConfigEntry.runtime_data`
use throughout; the Docker and pull-request gates enforce that result.

## Covered

- [Battery optimisation](battery-optimisation.md) compares import,
  preservation, self-consumption and export. `battery_runtime.py` binds
  the Energy Manager site, checks independent operating permissions and
  exposes per-family availability and blockers through `sensor.py`.
  `tests/test_battery_import.py` simulates the site, profile transition,
  interlocks, verified recovery after uncertain creation and final meter
  readback after withdrawal at 60, 180 and 300-second intervals. `tests/test_lifecycle.py` checks permission and
  horizon migration. `scripts/benchmark_battery.py` exercises 24 and 48 hours.
- `battery_schedule_adapter.py` uses Energy Manager's response-bearing
  refresh and tracked creation services. `tests/test_battery_schedule_adapter.py`
  exercises `tests/fixtures/enphase/managed_inventory.json`, invalid and
  pending reports, uncertain IDs and ownership checks. `battery_schedules.py`
  and `storage.py` preserve original settings across restart.
  `tests/test_disabled_schedules.py`, `tests/test_schedule_recovery.py`
  and `tests/test_schedule_storage.py` cover in-place overrides, overlapping
  windows, supersession, ambiguous creates and recovery. Weekly records can
  recur after a failed cleanup. No live execution or expiry guarantee is claimed.
- `battery_observation.py` checks configured ratings, reserve and shutdown
  floors, grid protections and directional power. `tests/test_battery_observation.py`
  exercises delayed readings and verifies that `battery_optimisation.py`
  reprices both current and competing schedules for reduced delivery.

- [Battery discharge](battery-discharge.md) uses a separately gated executor,
  durable request reservation and command-specific reconciliation.
  `test_battery_export.py` checks economics, `test_coordinator.py` and
  `test_lifecycle.py` check orchestration and `test_export_limit.py` checks
  gateway retry protection. `test_battery_discharge.py` simulates the provider,
  duplicate cancellation, retry after timeout and late confirmation.
  `test_battery_export.py` compares shared and independent forecast balances
  and counts transitions when the last slot diverges.
  The synthetic contract fixture
  `tests/fixtures/battery_export/native_discharge_v1.json` exercises request
  deadlines, physical observation and terminal readback. Removal preserves
  unresolved commands and interrupted writes restore action budgets. The existing Enphase
  integration cannot supply the required native expiry.

- [Battery export recommendations](battery-export.md) use the shared forecast
  horizon and physical battery model with five-minute UTC trading cuts.
  The optional regular update interval changes coordinator scheduling and
  cache expiry independently of household slots. `tests/test_coordinator.py`
  and `tests/test_config_flow.py` check rescheduling, evidence and validation.
  `tests/test_inputs.py` replays a 24-hour mixed-cadence Amber forecast.
  `tests/test_battery_export.py` checks incremental value, forecast revisions, caps and the absence of battery
  commands or measured savings credit from recommendations alone.
  `tests/test_battery_pricing.py` checks repricing.

- Climate schedule restoration retains previously enabled schedules if Home
  Assistant stops before or during re-enablement. Recovery checks live state
  again and leaves schedules that were originally disabled alone.

- Availability warnings identify the mapped EV power sensor or control,
  household load source for model and Recorder failures, comfort helpers,
  and the affected forecast source for missing current intervals. Unknown
  issue text remains redacted. The coordinator omits stale EV power from
  availability logs only with fresh, non-restored unplugged and inactive
  signals. The plan retains the issue and power adjustments still require
  fresh measurements. See `tests/test_availability.py` and
  `test_disconnected_ev_power_warning` in `tests/test_coordinator.py`.

- Green charge validates the observed current against the charger before
  applying the planning rate to the next solar allocation. See `ev_modes.py`
  and `tests/test_ev_modes.py` for reductions, holds, exhausted adjustments,
  insufficient solar, invalid steps and notification checks.

- With a full home battery, synchronized solar export can support the
  expected forecast during the initial Green hold. `inputs.py` reads the
  shared Enphase sample clock. `vehicle_runtime.py` excludes discharge and
  `ev_modes.py` checks each interval. See
  `tests/test_ev_modes.py::test_verified_export_supports_first_green_hold`.

- During Automatic and Green starts, fresh 0 W reports while the charger switch and
  charging feedback are both off follow the unchanged meter report path.
  This preserves the requested current reservation while Enphase confirms
  the new setpoint. See `coordinator.py` and
  `tests/test_control_runtime.py::test_idle_start_meter_refresh`.

- Daily climate validation reuses preceding days within each held-out day.
  `tests/test_climate_engine.py` compares indexed heat and cool predictions with
  full scans. `tests/test_training.py` and `tests/test_storage.py` check that
  current models skip publication and equal histories still retry dirty writes.
  `tests/test_ai_schedule.py` checks detached snapshots and retry timing.
  `tests/test_forecasts.py` checks equal tariff rows and price changes.

- Green charging uses measured battery absorption, grid flow, confirmed zero
  export and forecast coverage to size starts. Distinct meter samples can
  trigger a reduction after the minimum 30-minute hold. Delayed Enphase
  receipts retain connection checks. See `ev_modes.py`, `vehicle_runtime.py`,
  `ev_adapter.py`, `tests/test_ev_modes.py` and `tests/test_ev_adapter.py`.
- During recovery, active export control retains a confirmed, owned zero
  limit when the current tariff still calls for zero. The saved baseline
  remains available for disarm. See `coordinator.py` and
  `tests/test_export_limit.py`.

- Shared numeric parsing rejects oversized readings. An overflowing calibration
  factor leaves the original forecast unchanged. A nonfinite factor still uses
  the neutral multiplier and normal rounding. See `tests/test_planner_values.py`
  and `tests/test_forecast_calibration.py`.

- Scoped pauses survive independent operator requests, automatic backoff,
  partial resume and serialisation. Recovery permits owned HVAC releases
  without admitting acquisitions. Native EV and HVAC boundaries bypass the
  interval fingerprint when a fresh decision is due. See `safety.py`,
  `coordinator.py`, `tests/test_safety.py`, `tests/test_coordinator.py` and
  `tests/test_force_active.py`.
- EV authorisation ends at the first applicable tariff or allocation boundary.
  Scheduled fallback and legacy manual starts obey the same price limits.
  Uninterrupted ordinary charging
  stops before an unfunded premium slot. Premium renewal requires funded
  stop time and a denied renewal cannot bypass a safety stop. Continuous charging considers
  ordinary prices first and contradictory zero meter deltas cannot refund
  command exposure. See `tests/test_ev_dispatch.py`, `tests/test_ev_runtime.py`,
  `tests/test_ev_optimization.py` and [EV scheduling](ev-scheduling.md).
- Enphase profile compensation respects intervening selections, retains
  uncertain ownership until readback and unwinds unsent acquisitions. Conflict
  checks use the preceding observation for the same selector, including
  confirmed restores. Older records without a selector are a fallback only
  when no recent record identifies the current selector. The aggregate
  restore record consumes no additional allowance. A report during
  persistence cannot resolve a cancelled dispatch. Local refusals consume no
  rolling allowance. Interruptions after service dispatch count as attempted
  commands, even if saving the result fails. See `tests/test_enphase_recovery.py`,
  `tests/test_enphase_adapter.py`, `enphase_profile_select.json` and
  `tests/test_control_runtime.py`.
- Climate timing changes invalidate saved work independently of model learning.
  Missed starts and expired phases cannot authorise delayed commands, even
  between zone writes (see `tests/test_control_runtime.py`). Discarded
  projections no longer reserve load in EV or battery decisions and recovery
  preserves required releases.
  Weather evidence expires from its original timestamp even on cache hits.
  See `tests/test_climate_engine.py`, `tests/test_planner.py` and
  `tests/test_weather_outage.py`.
- Energy forecasts use declared duration for ordered buckets and stop at
  invalid timestamped readings. Coarse slots require continuous coverage
  and average the covered buckets by duration. Sparse readings cannot
  bridge missing intervals (see `pv_sparse_interval_energy.json`).
  Export cost, profile value and EV start comparisons account for finite
  or zero limits over partial holds. EV costs split the charging period
  at the cooldown boundary, including in battery simulation. See
  `tests/test_ev_optimization.py`. Uncertain restoration cannot fund a
  profile change. The next export label follows
  the earliest transition. See `tests/test_forecasts.py`,
  `tests/test_export_limit.py` and [planning and control](planning-and-control.md).

- Current state publishes Home Assistant's reported temperature unit alongside
  live climate readings and targets, including low/high targets. The unit is
  omitted when the source lacks a valid unit or supplies no temperature details.
  The summary uses the live reading when the head reports a non-Celsius unit.
  `tests/test_sensor.py` checks Celsius, Fahrenheit, and omission cases through
  the Recorder-bounded sensor attributes and replays the data shape in
  `tests/fixtures/live_schema/climate_zone_temperatures.json`.
  See [planning and control](planning-and-control.md#feature-reference).
- The Climate control active entity opts into Home Assistant 2026.11's in-place
  entity ID changes. Its store and coordinator subscriptions continue publishing
  under the new entity ID and are cleaned up on unload. `tests/test_ha_runtime.py`
  exercises rename and unload through the actual entity registry and platform.
- Operator guides explain how [Home Assistant Action history](stable-release.md#example-setup)
  complements verified Planner activity, when to use [ABRP SoC](ev-scheduling.md#charging-observations),
  and how to interpret optional [Enphase radio diagnostics](export-limit-timing.md).

- Local integration branding ships all eight Home Assistant PNG variants under
  `custom_components/ha_energy_planner/brand/`: transparent light/dark icons at
  256×256 and 512×512, and light/dark wordmark logos at 548×256 and 1096×512.
  SVG sources preserve the approved calendar geometry and exact banner colour
  samples. Legacy component-root and GitHub asset copies use the same mark.
  `docs/branding.md` documents the specification and regeneration; design
  concepts live outside the packaged component. Acceptance includes PNG
  dimensions, alpha bounds, palette and package-content inspection, plus the
  full `scripts/docker-validate.sh` gate.

- Calendar publication selects reconciled records before constructing returned
  Home Assistant `CalendarEvent` objects; current-plan window expansion remains
  before filtering. Confirmed history participates in reconciliation within a
  365-day and 1,000-record retention ceiling; load normalization also compacts
  legacy Store data so repeated calendar reads and saves remain bounded.
  Each history merge and discrete action confirmation normalizes saved pending
  records once before reconciling them.
  Legacy records are validated and filtered by age before chronological selection
  of the newest 1,000 confirmations, regardless of saved list order. Unsorted
  history and persisted reload regressions are covered by
  `tests/test_calendar_history.py` and `tests/test_storage.py`.
  `tests/test_entity_publication.py` verifies one reconciliation per calendar
  state write across state, attributes and alarms, including empty calendars.
  It also exercises HA's repeated property sequence,
  historical ranges, archived UID suppression, offset-aware ordering, expiration,
  replans, options, live feedback and ownership changes without replanning, plus
  repeated Next actions compaction and nonmutation. `entity.py` combines Store
  conversion and normalization in one walk; `sensor.py` shares the current AI
  fingerprint only within one getter call. `tests/test_entity.py` preserves
  dataclass, datetime, enum and tuple/set behavior; full-shape Next actions
  profiles and freshness tests are in `tests/test_next_actions_publication.py`.
  Synthetic measurements and the unresolved live latency are documented in
  `docs/entity-publication.md`.

- Reproducible cloud development: `Dockerfile.dev` and `scripts/ha-dev.sh`
  build pinned HA/Python/test tooling, preserve proxy and session CA trust, and
  recreate an owned development container without running tests at startup.
  `scripts/docker-pytest-fast.sh` reuses that container. The pinned manual
  `ha-runtime` Compose profile is opt-in. `tests/scripts/test_ha_dev.py` covers
  lifecycle, stale-image rejection, checkout isolation and command failures;
  `docs/cloud-development.md` documents saved setup/start commands. Full acceptance
  remains `scripts/docker-validate.sh`; saved cloud-template updates are external.

- Amber tariff coverage uses declared native interval ends and durations in both
  price sampling and the planning/lifecycle grid. Only the documented aligned
  30-minute `per_kwh` interval starting at second 1 is translated to a half-open
  interval starting at second 0. Malformed, inconsistent, ambiguous or overlapping
  native intervals fail closed, including conflicting row durations in nested
  payloads or alternate key spellings. Real gaps and insufficient horizons remain unsafe.
  Freshness checks, negative prices, high-resolution boundaries and export-setting
  cooldowns retain their safety rules. Bounded forecast diagnostics report source
  validity/freshness, normalization count, leading/internal/tail gap counts and
  `next_retry_at`. Known validity boundaries within two seconds of collection
  share one refresh after both sources are valid, including when context building
  crosses the deadline. A fixed pending window bounds rescheduling; monotonic
  elapsed time limits actual retries to once per 30 seconds. Recovery or teardown
  cancels the pending timer; cancellation without execution permits replacement.
  Evidence: `tests/test_forecasts.py`, `tests/test_inputs.py`,
  `tests/test_coordinator.py`, existing export/cooldown tests and the sanitized
  `tests/fixtures/tariffs/amber_boundary_2026_11_04.json` import/export replay.
  [Tariff coverage notes](tariff-coverage.md) record schema provenance and the
  limits of the historical evidence. Full validation remains
  `scripts/docker-validate.sh`; no live improvement is claimed from replay.

- CI hang recovery: real registry, vehicle-options, conditional-options and
  upgrade tests initialize config entries before loading the entity registry,
  satisfying HA 2026.11's startup dependency. Empty registry loads have ten-second
  bounds; upgrade and repair tests initialize the frame helper. The existing
  runtime cases reproduce the original stall without these prerequisites.
  Coverage and runtime-compatibility jobs time out after 15 minutes, and pytest
  dumps blocked-thread stacks after 60 seconds. The required summary continues
  to reject failures and cancellations. See `docs/validation-warnings.md`;
  the complete acceptance gate remains `scripts/docker-validate.sh`.

- The approved Planning Hub artwork supplies a 1280 × 640 social preview,
  light/dark 1200 × 400 README banners and 18 page-specific wiki banners.
  `scripts/generate-doc-banners.cjs` renders editable SVG headings over shared
  artwork and checks text widths before PNG export; `docs/images/README.md`
  records provenance, regeneration and the separate social-preview upload.
  The imagery is conceptual, with no measured forecast or savings claim.
  This changes documentation presentation only. Full validation remains
  `scripts/docker-validate.sh`.

- The README presents concise features before a compact light/dark screenshot gallery and keeps project badges visible outside expandable sections. Its installation guide links to the Marketplace listing, documents the Home Assistant 2026.12.0 minimum and explains how to add the repository from a link. The bug report form accepts both Marketplace and HACS as installation methods. `docs/planning-and-control.md` describes behavior, compatibility requirements and safety limits. `docs/images/README.md` records the shared Planning Hub banner artwork, screenshot provenance, theme handling and capture limits. Full validation remains `scripts/docker-validate.sh`.

- UI-only configuration is declared by `CONFIG_SCHEMA` delegating to `cv.config_entry_only_config_schema(DOMAIN)` in `__init__.py`, as required by hassfest for integrations with `async_setup`. The helper is imported when validation runs so standalone planner tools remain usable without Home Assistant installed. `tests/test_ha_runtime.py` covers normal configuration and unsupported domain YAML. Integration services remain registered in `async_setup`; service tests and the Docker smoke gate cover service registration.

- Safe AirBase Off acquisition: `daikin_memory.py` reads fresh mode-specific control, zone and model resources through the registered core Daikin runtime, with matching native switch/thermostat indices, index-bound controller fingerprints, and complete heating/cooling targets that satisfy restore bounds/step checks before acquisition. `hvac_adapter.py` captures these memories before wake, retains legacy fail-closed behavior when disabled or incomplete, and restores changed-mode targets before the original recalled mode and confirmed Off. `executor.py` monitors manual changes before native reads and ownership persistence, cancels superseded preparation without device compensation, rechecks execution-window/helper/production authority after reads and persistence, flushes ownership before dispatch, uses the owned controller mapping for release, and separates per-attempt compensation from original lifecycle intent; `hvac_control.py` freezes missing/original baselines. `coordinator.py` recognizes only source-proven, bounded zone-induced head activation and issued Dry null-target feedback; `tests/test_control_runtime.py` replays the complete Off/Dry → cooling → Off/Dry transaction with real HA events and explicit head/zone supersession. The `hvac_safe_off_start` option defaults off; options/translations, README and `docs/hvac-restoration-recovery.md` explain scope, provenance, bounds and bounded recovery. `tests/test_daikin_memory.py` covers the sanitized read-only `tests/fixtures/hvac/airbase_off_dry_memory_2026_10_31.json` payload (two physical zones, eight encoded slots, Off/Dry and absent `dt7`), hidden Off targets, distinct mode memories, capability/identity rejection, swapped registry indices, controller replacement before/during coast-resume reads, conflicting lifecycle/attempt authorities, unrestorable captured head targets, exact bounds, failed restoration, manual supersession including indirect shared-head clamps, read-only reconciliation and serialized snapshots alongside the existing replay and safety suites. It also verifies that unavailable or mismatched fresh readback cannot clear manually superseded-head zone evidence, and that recovery can reopen only a safe owned airflow path before restoring all original memories. Full validation remains `scripts/docker-validate.sh`; no integration deployment or live equipment acceptance is implied.

- Mode-specific restoration: `hvac_adapter.py` freezes lifecycle target exclusions across reload, keeps pre-command head/zone rollback snapshots separate from original durable lifecycle targets, and rejects target-changing synchronized takeover before device writes when hidden targets or off/different original modes cannot establish reversibility. `hvac_control.py` independently prevents post-acquisition feedback filling missing climate baselines at prepare, success and failed rollback boundaries. A confirmed off head with saved targets outside finite published zone bounds retains evidence and exposes `hvac_zone_restore_operator_required`; unavailable bounds retain ordinary pending status. `sensor.py` exposes the durable recovery blocker separately from input health and tolerates non-mapping legacy main snapshots without losing their diagnostic evidence. `tests/test_hvac_restoration_baseline.py` replays a minimal synthetic off19 → heat19/zones20 → cool23/zones24 → cool17/zones17,19 → heat19 → off sequence, reload, supported/unsupported topology, exact same-mode restoration, delayed/time-out feedback, asynchronous clamps, manual supersession, and rollback after rejected first/later zone writes during an owned refresh while preserving original final-release settings. Existing command-uncertainty, room-demand, prospective thermal and minimum-cycle regressions remain in the full gate. `docs/hvac-restoration-recovery.md` documents the conservative off/mode-change acquisition limitation and bounded operator handoff; no legacy record is silently migrated, discarded or auto-resolved. Full acceptance remains `scripts/docker-validate.sh`; live controls and credentials are out of scope.

- Prospective thermal timing retains the room-demand gate introduced by PR #145.
  Qualified active heating rates alone cannot acquire comfortable rooms; the
  joint regression in `tests/test_prospective_thermal.py` requires separate room
  demand before testing fallback timing. Source, topology, setpoint and subset
  compatibility remain required, with no change to electrical/economic readiness.

- Mode-independent HVAC demand: `hvac_direction.py` records equipment state and
  evaluated peak time for diagnostics without granting it demand authority.
  `planner_hvac.py` keeps mapped-room passive drift/coast unknown without qualified
  per-room evidence; current outdoor weather cannot invent a 0.5°C/hour room
  trend. `constraints.py` rechecks both heating and cooling for new fallback
  acquisition while preserving confirmed lifecycle continuation.
  `tests/test_hvac_demand.py` replays the sanitized 26 October decision/tariff
  snapshot, varies mode, weather, energy opportunity and qualified drift, and
  checks stale queued actions, manual override and occupancy. Existing timing,
  equipment-compensation and independent-zone tests retain explicit demand or
  ownership evidence. `docs/hvac-demand-assessment-2026-10-26.md` inventories
  available/unconfigured inputs and separates decision-time evidence from later
  observations. Economic validation and measured-energy requirements are unchanged.
  Full acceptance remains `scripts/docker-validate.sh`; no live controls are changed.

- `hvac_direction.py` separates acquisition permission from decision policy,
  requires actual or recent qualified passive room demand for new mapped-room
  fallback acquisition, irrespective of equipment mode.
  Weather alone cannot preheat comfortable rooms to the upper boundary. Mixed
  room needs retain normal comfort authority. `planner_hvac.py`,
  `climate_optimizer.py`, `climate_runtime.py` and `constraints.py` enforce the
  direction through candidate generation, incumbent revalidation, incompatible
  ownership release and execution of queued actions, preserving safe stops and
  original restoration. `preconditioning.py` exposes the reason and room inputs,
  retaining confidence, manual override, occupancy and missing-input blockers
  ahead of no-demand explanations in ordinary and independent-zone fallback.
  `tests/test_hvac_direction.py` includes sanitized 24 October snapshots, recent
  versus stale/unqualified drift, cooling-only demand checks from idle, invalid
  settings, both planning paths and stale-plan rejection. The December noon
  regression in `tests/test_hvac_demand.py` uses synthetic forecasts to verify
  outdoor corroboration, repeated observations, missing deadlines and queued-start rejection for room
  and thermostat feedback. `tests/test_climate_engine.py` verifies that a negative
  price cannot justify an economic start when the predicted mode differs or demand stays below 100 W.
  `tests/test_coordinator.py` exercises a queued start across subthreshold changes
  to a mapped room or its limits in both AI and deterministic modes.
  Metadata-only zones
  retain Daikin-based heating through execution, while explicitly configured
  temperature-sensor loss still blocks acquisition. See the decision
  assessment in `docs/climate-decisions.md` for evidence limits; full acceptance
  remains `scripts/docker-validate.sh` and no live benefit is claimed from tests.

- Release 1.4.0 synchronizes the manifest and project version and requires Home
  Assistant 2026.10.0. The README follows a short overview/features/install/
  compatibility/documentation structure. Detailed operator material is retained
  in the wiki; [the documentation map](stable-release.md#operator-documentation)
  identifies installation, configuration, actions/examples, limitations,
  troubleshooting, vehicle profiles, fallback recovery, climate guards, action
  accounting, confirmed calendar history and Export Limit guidance. Existing
  wiki pages are corrected where their v1.0 instructions conflict with current
  behavior. No planner or executor behavior changes in this preparation.

- Export Limit calendar presentation merges only contiguous intervals with the same desired setting, preserves each tariff price and local interval boundary in the description, and labels planned windows separately from confirmed device actions. Existing confirmed action history gains the confirmation label without changing IDs or timestamps. `tests/test_export_limit.py` and `tests/test_calendar_history.py` cover unchanged negative/nonnegative prices, sign changes, gaps/overlaps, provisional windows and idempotent history readback (`calendar.py`, `calendar_history.py`). Tariff policy and command dispatch remain independent of presentation grouping.

- Confirmed state-changing Export Limit baseline restorations have an explicit Restored label and the confirmed Disabled/0 W/nonzero setting in calendar history. `enphase_export_limit.py` derives restoration outcome identity from the durable request label and request timestamp, including already persisted requests; `calendar_history.py` admits this specific manual-plan outcome without accepting unrelated manual actions. Entries retain the first planner-observed confirmation time as a one-second execution marker, not a measured duration. `tests/test_export_limit.py` covers baseline 0 W → Disabled → restored 0 W → Disabled, Disabled/nonzero baselines, delayed and pre-request feedback, repeated reconciliation/outcome recovery, distinct subsequent restorations, no-op release, failed/rejected/uncertain service requests and baseline retention across pending-state reload. `tests/test_calendar_history.py` rejects unsupported or malformed restoration outcomes and distinguishes slew-only restoration from planned intent; `tests/test_storage.py` verifies confirmed history persistence, reload and idempotence. No external payload contract changes, version bump or live-device validation are included.

- Configuration recovery follow-up: `__init__.py:_async_update_listener` treats changed mappings/subentries as topology changes; `coordinator.py:async_prepare_configuration_reload` restores owned assets before the reload handoff. Most non-hot-policy options also disarm and restore through `async_handle_options_update`; individual device-control toggles already restore only the disabled area. Thus an HVAC-only mapping or safety-option change can restore an unchanged export target. Preserving unaffected export ownership would require an asset-specific safety/evidence contract across option changes, unload, reload and re-arming, while retaining restoration on disarm/disable/target replacement. This history patch leaves those safety paths intact. The audit does not establish which exact changes caused each observed restore/reapply cycle.

- Independent Enphase Export Limit control defaults off, preserves existing profile identities, supports export-only configuration and shares production arming with one area-qualified dry-run cycle. Tariff source intervals retain aware UTC boundaries and normalized prices; a dedicated boundary timer rebuilds plans through existing locks. Stale prices hold the confirmed setting. Export Limit uses distinct asset/action kinds, budgets, cooldown, pauses and restoration (`export_limit_policy.py`, `enphase_export_limit.py`, `coordinator.py`, `executor.py`, `preflight.py`). Normal writes explicitly target the mapped upstream Export Limit Select (or a previously mapped sensor) and omit slew; Select readback resolves to the sensor with matching unique ID, gateway and config entry, and sensor attribute changes trigger reconciliation. Readback observation follows sensor registration, removal and renaming without a reload, with subscriptions cleaned up on shutdown. Duplicate-control validation compares the upstream config entry and unique ID so separate planners cannot own the same Export Limit via sensor/Select aliases. Profile mapping is optional and Profile control can stay off for export-only operation. General safe-state restoration skips the configured profile fallback when Profile control is off and there is no saved profile ownership; unavailable unowned profiles cannot block startup recovery or produce restore-failure notifications. Saved profile baselines remain restorable after control is disabled. Regressions cover configuration changes, startup re-arming, unload, enabled fallback and disabled owned-baseline success/failure (`tests/test_executor.py`, `tests/test_coordinator.py`, `tests/test_export_limit.py`); baseline/request persistence is flushed before dispatch. Pending requests resolve only on matching fresh gateway readback. Explicitly classified temporary pre-write rejections can enter bounded recovery; other rejections require operator recovery. External changes automatically retire superseded ownership and reconcile tariff intent after fresh, settled readback. Restoration retains exact original watts and slew until confirmed, including restart and unavailable feedback. Presentation distinguishes desired, pending, unconfirmed and confirmed states and preserves raw PV in assumed-curtailment previews. Deterministic regressions in `tests/test_export_limit.py`, public sensor/tariff live-schema fixtures, negative/zero/positive replay fixtures and the isolated Enphase HA smoke scenario cover these paths. The [Export Limit wiki guide](https://github.com/barneyonline/ha-energy-planner/wiki/Enphase-Export-Limit) documents upstream installer/opt-in prerequisites and control ownership.

- A Planner-owned Export Limit request retains its pending command and write block after the ten-minute timeout. `enphase_export_limit.py` clears that timeout pause on fresh matching confirmation from the same verified gateway. A newly reported rejection still requires operator resume, including when the gateway reports the requested setting. The confirmation, cooldown and pause release are saved together. Previously settled timeouts can also recover when the retained ownership and timing prove the original confirmation. Legacy identity-less confirmations and mismatched feedback retain operator recovery. The confirmation audit records submission and elapsed time when the service boundary is known. `plan_presentation.py` shows attributable pending and confirmed settings and updates the timeout status when reconciliation settles the request ahead of a new plan. Tests cover 33-minute enable and disable confirmations across restart, delayed reservation persistence, the full cooldown, mismatch and legacy behavior, and pending and settled status attributes. See [export timing](export-limit-timing.md).

- Export setting mutations share a dedicated 300-second minimum across normal policy, restoration and resumed retries. `export_limit_cooldown.py` keys durable reservations by upstream config entry, control unique ID and device ID, excluding entity aliases; `enphase_export_limit.py` persists reservations before dispatch and starts a separate full 300-second wait at the first fresh matching confirmation observed by Planner. Upstream `last_successful_readback` is a settings-read completion timestamp, not physical-change time. Repeated reads do not extend that observation deadline. Pending/uncertain commands retain ownership and block retries, while rejection retains its reservation across resume/restart. Exact restoration baselines survive cooldown deferral, and clearing restored ownership does not erase timing. Known unsent requests and no-ops do not consume budget or create successful control/savings evidence. An external intervention that retires an uncertain request starts a separate safety wait without recording Planner confirmation or applied control; repeated settlement observations retain the first deadline. Old timing schemas, present null legacy timestamps and invalid/future/backward clocks receive a persisted bounded conservative wait. Clock repair freezes the original restoration audit identity separately from reconciliation time, preserving idempotent confirmed calendar history across repeated rollback/restart replay. The existing stricter general interval also applies to restoration and cannot be shortened by editing options after a reservation. `coordinator.py` schedules one refresh at the earlier tariff boundary or eligible-change time (or immediately if input collection crosses eligibility), using current valid tariff/device evidence without queueing obsolete intent; diagnostics, next actions and calendar previews expose the cooldown reason and deadline. `tests/test_export_limit_cooldown.py` and updated `tests/test_export_limit.py` exercise latency, rapid sign changes, no-op cancellation, failures, persistence, aliases, recovery, exact 299/300-second boundaries, clock recovery, evidence blockers and presentation. See [export timing](export-limit-timing.md). Fresh, settled feedback readiness is retained independently of mutation readiness. `export_limit_policy.py` projects the confirmed zero/finite/disabled limit during deferral and valid eligible future intent only when no other blocker or restoration has authority. `planner.py` uses the same export cap for estimated costs while preserving raw production and on-site solar use. Regressions in `tests/test_export_limit_cooldown.py` cover tariff signs, above/below-cap surplus, exact eligibility, service blockers, pending/uncertain/stale readback, restoration priority and import costs, with no new commands or successful-control outcomes. These tests establish simulated requests and observed confirmations, not live physical timing.

- Export Limit accepts Amber's declared 30-minute first-second timestamp convention (e.g. 02:00:01Z–02:30:00Z) as the half-open control window [02:00:00Z, 02:30:00Z). `export_limit_policy.py` normalizes only an explicit numeric duration of 30 with exactly 29m59s between aware UTC timestamps and an exact half-hour end; it does not change prices, infer missing ends or relax other duration/gap/overlap checks. The detailed forecast retains precedence over convenience forecasts. `tests/test_export_limit.py` covers exact boundary sign transitions, both key styles, mixed timestamp conventions, DST, missing/invalid duration evidence, subsecond/other offsets, true gaps/overlaps and confirmed command deduplication; `tests/fixtures/live_schema/export_tariff_amber_first_second.json` preserves the sanitized observed payload shape in the full schema gate. The convention matches [Amber's API schema](https://github.com/amberelectric/public-api/blob/main/swagger.json). No live-device execution is claimed by these regressions.
- Export Limit rejects conflicting cadence aliases, inconsistent row durations, and UTC timestamps or inferred ends outside the supported range. Generic tariff sampling preserves a gap when a timestamp cannot be represented. The cache reuses unchanged source rows and revalidates a nested change on the same Home Assistant State before either ordinary or guarded retry dispatch. `tests/test_export_limit_cooldown.py` verifies cache reuse, structure changes, and price type changes that compare equal in Python. `tests/test_forecasts.py`, `tests/test_export_limit.py` and the export tariff live-schema fixtures cover parsing and dispatch offline.

- Export Limit lifecycle review regressions cover upstream Unconfirmed with retained pending intent, external slew changes during confirmation, rollback of unsent requests on persistence failure/cancellation, conflicting declared tariff cadence, startup recovery without unrelated Recorder evidence, independent toggles during startup grace, off-selector restoration presentation/timer cancellation, deferred unload while restoration is pending, preservation of other areas' failed restoration results, target races before restore dispatch, target-specific rejected-restore audit evidence, and immediate confirmed-restoration outcomes (`tests/test_export_limit.py`, `tests/test_lifecycle.py`).

- Temporary Export Limit rejection recovery persists up to three installer readiness checks for the mapped Enphase site. Only known pre-write availability failures qualify. A separate timer waits at least five minutes after an unsuccessful check and observes the durable cooldown and daily allowance. The checks validate installer form access, current tariff and fresh settled settings. Recovery uses guarded apply on the same Enphase runtime, with snapshot comparison under its write lock and a final Planner authority and tariff check after provider persistence and HTTP connection acquisition. It then uses the normal Planner confirmation path. Older runtimes require operator recovery. Failed startup activation and evidence-contract changes preserve only a resumable retry on the same gateway, otherwise the normal restoration path applies. After Home Assistant starts, an already-disarmed recovery can run a due read-only installer check while validation proceeds. An armed restart waits for the initial validation result. It rechecks the installer snapshot using the same attempt after production re-arms and activation preflight succeeds. Unrelated configuration reloads retain retry state and terminal pauses for the same enabled export control. Both dispatch paths stay closed across provisional activation, cancellation and restart. Replacement recovery after a device-only change validates from a disarmed state. Terminal pauses survive failed post-reload activation. Unsent rollback and refund persist together, and missing readback timestamps preserve the claim. A repeat rejection after startup sets a new deadline. Operator pauses, pending gateway requests, replaced Enphase runtimes and changed tariff intent can defer recovery before dispatch without consuming the affected attempt. A competing pending request or timeout before dispatch releases the reservation without charging the daily allowance or cooldown. The final guard runs after HTTP connection acquisition. A deferred startup-ready recheck preserves the already-counted attempt. No-ops and local pre-dispatch blocks consume no dispatch budget. Definitive rejections persist with the allowance charge in the same Store generation. An uncertain reservation recovered after a crash charges the allowance once. Clock repair persists bounded accounting timestamps for future-dated export attempts and bounds storage-error delay. Unknown, terminal and unresolved writes keep their existing operator or confirmation gates. Deterministic regressions in `tests/test_export_limit.py` cover changed intent and ownership, pending writes, restoration, exhaustion, stale inputs, restart, immediate startup validation and activation preflight, unrelated reloads, clock correction, target replacement, operator stop, tariff changes at the provider write boundary and unavailable hooks. `tests/test_storage.py` verifies allowance expiry after reloading a repaired timestamp. See [export timing](export-limit-timing.md).

- Export Limit review regressions preserve the restart-resumable handoff before a provisional disarm, verify confirmed gateway settings and the previous cooldown at the final HTTP guard, and stop automatic retries on definitive pre-write installer or gateway rejections without charging a command. The companion Enphase test exercises an entry reload while the retiring guarded request still owns its durable reservation. Additional regressions exercise atomic operator cancellation and startup handoff, acknowledged and cancellation-drained Store saves, pre-send retirement, atomic reservation rollback, and rolling allowance expiry from actual guarded dispatch. The Export Limit retry regression injects Home Assistant Store write failures and cancellation while a reservation save is in flight. Further tests exercise operator disarm while startup cleanup holds the command lock, validation and reactivation returning after cancellation, durable rollback in an open save batch, the final retry during Enphase reload, and definitive rejection when cleanup fails or times out.

- Export Limit regressions also cover operator disarm during an options handoff, restoration after a transient disarm Store failure, bounded installer rejections before dispatch, and a same-site replacement gateway with matching settings. The companion verifies the supplied gateway identity on a fresh read and classifies definitive HTTP rejections from response headers.
- `tests/test_export_limit.py` exercises Automatic Control switch-off during a guarded write and verifies that the retry and reservation are refunded while startup cleanup waits. It also covers explicit Resume after a verified same-control gateway replacement, including an uncertain dispatch whose receipt was never saved, and checks that a replacement or missing gateway identity during an alias save leaves the original restoration baseline intact.
- Export Limit replacement regressions verify that matching replacement feedback preserves retry and restoration ownership, and that pending commands expire without recording success. Explicit Resume keeps the original attempt accounting. The Enphase companion exercises stale single-row settings against current inventory and retries a failed durable confirmation clear before reload.
- `tests/test_export_limit.py` verifies that Resume preserves a settled baseline after a control remap. It also exercises a pending restoration across a Sensor-to-Select alias save and checks that only fresh, settled feedback from the original gateway can confirm it.
- Selective Export Limit resume retains only effectively active pauses, preserving legacy string asset selectors without creating or reviving unrelated pauses. Export tariff confidence accepts the existing input layer's four confidence aliases and fraction/percentage encodings, rejects invalid or below-threshold evidence, and is rechecked before execution. Reproduced resume and low-confidence dispatch defects are covered in `tests/test_export_limit.py` (`coordinator.py`, `export_limit_policy.py`, `executor.py`).

- Upgrades remove current and legacy separate EV start/stop mappings, retaining the configured charger switch and saved recovery snapshots and command identity. Missing original controls retain ownership. Explicit dispatch evidence is preserved in audit and rolling-attempt storage, so partial commands followed by target loss still consume allowance while local rejections do not. Regression coverage is in `tests/test_config_flow.py`, `tests/test_lifecycle.py`, `tests/test_executor.py`, `tests/test_action_limits.py`, and `tests/test_storage.py`.

- Main thermostat shutdown feedback is scoped through service dispatch, confirmation and a bounded settling period of at most three minutes. Configured zone climates may turn off and lose target attributes without triggering manual override; user attribution, unrelated ancestry, unexpected targets/modes, auxiliary changes, unrelated zones and events outside the matching command transition or deadline remain excluded. Adapter regressions exercise successful and failed restores (`tests/test_hvac_adapter.py`).

- EV and climate action limits remain configurable (defaults 10 and 12 respectively, with a 60-minute manual HVAC override; existing values preserved). The optimizer distinguishes physically feasible candidates rejected by the rolling action allowance from capacity/price shortfalls, and notifications expose the limit and remaining allowance. Regression tests cover exhausted/one-action allowances, recovery after raising the cap, physical shortfalls, and actionable notifications (`tests/test_ev_optimization.py`, `tests/test_executor.py`). Safety-stop accounting remains conservative.

- Active legacy HVAC cycles resample fresh timestamped import prices on their persisted tariff grid, avoiding false cancellation when refresh times move. Genuine price changes and source gaps still reject the cycle (`tests/test_inputs.py`). Successful acquisition retains the original main baseline separately from unresolved recovery; subsequent coast commands and a new executor preserve that baseline. Release restores main/zone target dependencies before damper closure or main shutdown, including dynamic Daikin bounds and mandatory off cleanup after persistence failures or cancellation (`tests/test_executor.py`, `tests/test_hvac_adapter.py`). Climate diagnostics distinguish model learning, legacy rejection, execution, and pending restoration with readable bounded blocker/target attributes and legacy non-mapping ownership compatibility (`tests/test_diagnostics.py`, `tests/test_planner.py`, `tests/test_sensor.py`).

- Preconditioning acquisition survives the next planning cycle when heating from at or below the lower comfort boundary or cooling from at or above the upper boundary. Opposite-boundary handoffs remain active, and scheduled coasting boundaries override stale persisted phases. Home/away, mirrored heating/cooling, manual override, missing evidence, and unsafe-input regressions are covered in `tests/test_planner.py`.

- EV battery economics prepares forecast validation, terminal value and slot inputs once per synchronous search. Each candidate resumes from the baseline stored energy and running cost at its first changed slot. Self-consumption and backup reference cases verify the rows visited and cover partial or elapsed slots, reserve, negative prices, solar and HVAC. The full-horizon search has a five-second performance gate (`tests/test_ev_optimization.py`).
- The EV search prepares slot prices, solar surplus, carbon intensity and learned charge bands before evaluating candidates. Capacity increases still invalidate in-flight decisions immediately. One worker persists the latest reservation independently of the coalesced planner refresh and drains observations already accepted when unload begins and retries a failed reservation write at handoff. Tariff digest reuse requires matching detached tariff content and freshness evidence. Payloads that cannot be cached keep the bounded digest check. Plan staging references unchanged replay and dry-run history by canonical index, preserving the previous accepted plan on an interrupted save. Regressions cover these paths in `tests/test_ev_optimization.py`, `tests/test_coordinator.py`, and `tests/test_storage.py`. `tests/test_control_runtime.py` reopens the real Store while a Core refresh remains blocked and after shutdown begins. It also verifies a single persistence worker across cancelled unload.
- Recovery tests preserve operator disarm during interrupted writes and retry startup restoration when devices still under planner ownership report readiness. A delayed native cap readback can complete restoration without repeating the write. Ownership, capacity, premium exposure and the allocation deadline remain live while a release is being saved. Manual stops, scheduled stops and recovery compare meter and control timestamps before releasing ownership. Setup and unload retain evidence from the original native charger, including a positive reading followed by unavailability. Below-reservation draw timestamps use the coalesced Store worker without requesting a replan. Confirmed stop evidence can settle premium exposure while cap restoration is pending. If delayed activity falls inside an interval omitted from bounded stop history, settlement uses a later retained stop. The Recovery sensor reports a terminal save failure (`tests/test_control_runtime.py`, `tests/test_ev_runtime.py`, `tests/test_storage.py`, and `tests/test_recovery_presentation.py`).
- Device service calls reject unavailable targets before dispatch, including during compensation; pending restoration is retained for retry. An Enphase pre-dispatch rejection consumes no command attempt and restores prior ownership without sending compensation. If startup recovery is waiting for the saved Enphase profile, it retries when the profile option returns. Never-pressed buttons remain usable, and expired manual-helper cleanup waits silently for availability (`tests/test_adapter_helpers.py`, `tests/test_control_runtime.py`, `tests/test_ev_adapter.py`, `tests/test_enphase_adapter.py`, `tests/test_coordinator.py`).
- Weather service calls wait until the configured entity is present and available; unknown current weather conditions still allow fetching forecasts; unavailable entities use only freshness-bounded cached forecasts and recover on the next fetch (`tests/test_coordinator.py`).
- Startup input warnings have a bounded 30-minute grace without bypassing input safety. Persistent outages warn after the deadline and preserve their original duration; new or repeated outages warn immediately even while other inputs are starting (`tests/test_coordinator.py`).
- Zone restoration retains incompatible targets without repeated device or scheduler-guard commands, releases other eligible states, and retries the original target after recovery, and accepts an already-observed baseline despite changed command bounds (`tests/test_hvac_adapter.py`). Plan health exposes unresolved durable HVAC restoration as degraded independently of input quality and handles legacy non-mapping HVAC ownership (`tests/test_sensor.py`).

- Actuator recovery metadata uses atomic Home Assistant Store writes with an
  explicit successful-write acknowledgement. Home Assistant's logged write
  failures cannot acknowledge the pending generation or permit new device
  dispatch; shutdown-deferred writes must be flushed before acknowledgement. `tests/test_control_runtime.py` injects real
  Store write failures before EV, HVAC and Enphase commands, verifies retries,
  and recovers interrupted commands using newly constructed HA/Store/executor
  instances and persisted ownership/reservations. The compatibility matrix runs
  these contracts on the minimum, pinned and stable Home Assistant versions.
  Supported compatibility images and the full-suite coverage job use combined
  execution. Test failures and interpreter crashes fail the gate
  (`tests/scripts/test_docker_compatibility.py`).
- Operator disarm revokes command authority and restores owned HVAC before
  flushing the resulting state. Real Store tests cover disk failures and
  write failures during shutdown after takeover, including partial restoration failure,
  retained durable recovery evidence, listener updates, and successful retries.
  Acquisition continues to require its explicit durable flush.
- Continuous EV windows minimize total energy cost, including fractional final
  slots and solar opportunity cost; configured carbon preferences and current
  session anchoring remain enforced. `tests/test_ev.py` checks an independent
  exhaustive cost oracle, and `tests/test_executor.py` overlaps EV transactions
  across persistence, cancellation, failed dispatch and stop confirmation.
- Observation sequences in `tests/fixtures/decision_replay/` regenerate plans
  and execute them across successive refresh times with real HA services and
  storage. They verify charging allocations, exact commands, manual stops,
  stale-input safe stops, resumed planning, and both autumn ready-by occurrences.
  These supplement the existing constraint-only supplied-plan replay fixtures.
- Custom integration scaffold, config flow, options flow, entities, services,
  diagnostics, and versioned Home Assistant `Store` persistence are present.
  EV price limits use optional values. Clearing a limit disables it. Emergency
  price and budget require Departure priority. Hidden values are retained
  through the options merge.
  `tests/test_config_flow.py` covers section-local conditions, omitted values,
  repeated disable/enable edits, and native serialization and validation.
  `tests/test_conditional_ev_options_runtime.py` exercises complete forms through
  HA's options manager, including default injection, stale hidden submissions,
  persisted values on reopen, independent thresholds, and changes to the
  departure price policy. CI runs this contract on the pinned minimum and stable.
  The manifest classifies Energy Planner as a service integration so configured
  entries remain visible on the main Devices & services integration page rather
  than being routed to the Helpers-only experience.
  Diagnostics expose redacted entity/service mapping, input-health metadata,
  plan metadata, bounded recent outcomes, and compact
  Store summaries rather than relying on unbounded raw Store inspection.
  Store load normalizes known schema fields so missing or malformed older data
  falls back to safe list/dict defaults while preserving unknown metadata, and
  malformed persisted execution timestamps are ignored instead of raising
  through safety-gate evaluation.
- The enabled-by-default **Climate control active** binary sensor follows per-entry
  HVAC ownership, independently of command authority or compressor activity. Store
  callbacks publish acquisition before command dispatch and retain On during coast,
  uncertain commands, failed restoration and persisted reload recovery. Manual
  override timers and EV/Enphase ownership alone do not activate it. Callback
  removal on entity unload and isolation of observer failures protect recovery.
  `tests/test_climate_ownership_sensor.py` covers these transitions, slow persistence,
  entry isolation and legacy evidence; `scripts/docker-ha-smoke.sh` verifies real HA
  registration and acquisition/manual-release On/Off states. The smoke automation
  waits for its synthetic tariff, PV, room-temperature and automation inputs before
  explicitly replanning; `tests/scripts/test_smoke_startup.py` exercises late, missing
  and unavailable startup inputs through Home Assistant's actual script runner.
  The explicit-Off
  automation guard and its manual/emergency priority limitations are documented in
  `docs/climate-decisions.md`.
- The primary user-facing status surface includes **Armed**, **Current
  state**, **Next actions**, and the read-only **Plan** calendar. Diagnostic
  **Decision summary**, **Plan health**, **Current load forecast**, **Planning
  duration**, and **Load forecast coverage score** sensors provide deeper
  bounded evidence without cluttering that primary surface. Armed reports
  effective command authority: a persisted arm request remains visible in attributes but
  stale or incomplete reviewed production evidence keeps the entity off with a
  stable blocking reason. Manual arming re-runs preflight and cannot cancel safe
  recovery or grant apparent authority while that evidence is invalid. Current
  state publishes actual configured entity snapshots and ownership only for
  enabled control areas; Next actions mirrors that enabled-area summary and
  excludes disabled-area actions from its bounded decision evidence and action
  count. The Plan calendar expands allocated EV slots into contiguous charging
  windows with explicit start and stop times instead of showing the planner's
  short recheck interval, groups event evidence into readable bulleted sections,
  renders embedded timestamps in Home Assistant's local timezone, and omits
  future actions for device-control areas whose selector is off. Only confirmed
  activity persists per entry alongside the committed plan, without automatic
  expiry, and remains queryable after replan, reload, restart, or disabling control.
  EV windows require physical charging feedback; climate phases require committed
  ownership and matching live mode. Discrete profile/stop/release actions require
  a successful adapter outcome. Service acceptance alone never confirms a charging
  or climate window. State callbacks record feedback synchronously, including queued
  start/stop events. Delayed EV starts can confirm one elapsed allocation, with an
  active allocation taking precedence. Each device transaction captures committed
  phase ownership before later actions; stop feedback records valid old-state
  evidence before closure, including ownership/outcome persistence waits.
  Feedback-only calendar updates read confirmed starts for the affected
  device. Unrelated control areas are excluded before rendering. Capture
  observes committed phase ownership
  even when the plan generation changes, a later action raises, or execution
  completes after the command deadline. Exact-deadline phase starts retain a
  positive estimated interval; future phases and later independent acquisitions
  cannot confirm an expired action. Recovered elapsed phase evidence coalesces
  with the same confirmed start; stale execution snapshots cannot shorten the
  newest running phase estimate. During the Store acknowledgement, feedback
  uses the proposed window when the accepted plan has no matching confirmed
  window. Setup subscribes to calendar feedback before its first refresh,
  then hands off to the normal input listeners when initialization finishes.
  Confirmed activity is saved
  even if the proposed plan is superseded. Successful discrete outcomes survive
  plan replacement and elapsed presentation deadlines. Presentation resolves vehicle transitions on
  the live coordinator and rechecks its generation before committing the plan.
  Current calendar state and date-range queries use the same reconciled events.
  Unconfirmed elapsed plans are discarded; estimated ends are labelled explicitly.
  Confirmed phase starts remain distinct across real restarts. `calendar_history.py`,
  `tests/test_calendar_history.py`, `tests/test_calendar.py`, and
  `tests/test_storage.py` cover reconciliation, bounded metadata, malformed
  records, range boundaries, deduplication, and storage reload;
  `tests/test_coordinator.py` and `tests/test_calendar.py` cover superseded
  confirmations and vehicle-swap generation safety.
- Planner performance boundaries are deterministic: decision fingerprints retain
  at most 2,048 entries per material container while Home Assistant state revisions
  preserve change detection outside that compact payload. Forecast parsing validates
  complete source evidence before applying the 576-interval publication ceiling,
  selecting the requested horizon when that ceiling is needed, preserving malformed/overlapping tariff rejection, valid bucket
  predecessors, global cadence, energy durations and legacy timestamp semantics.
  Climate search retains its 500,000 slot-evaluation ceiling, covering every
  near-term start/target pair for a 24-hour horizon with both modes ready, a
  90-minute lead and seven temperature targets. Advisory
  weather retrieval completes before planner-lock acquisition; configuration and
  forced-refresh races release the lock and prepare again before planning.
  Regression coverage lives in `tests/test_forecasts.py`,
  `tests/test_coordinator.py`, `tests/test_climate_engine.py`, and
  `tests/test_refresh_timing.py`. Additional regressions cover the 12-hour
  dual-mode search with nine supported targets between 20–24°C and exercise the
  locked weather consumer during selector, interval, freshness, force and
  selector-addition races, asserting that weather requests stay outside the lock.
- Planning boundaries retain their original deadlines under repeated state
  changes while honoring the non-manual refresh floor. The refresh and execution
  changes reduce repeated work on the coordinator path used by tariff and cooldown
  wakeups. EV horizon extension shares tariff and PV state reads and parsed series
  across both grids, including primary and secondary PV freshness and the previous partial
  tail. Within one refresh, both grids reuse expected and upper household load
  averages for slots with the same start and duration. Extending a partial slot
  recalculates both averages. Each horizon still evaluates its own forecast
  coverage and health. The EV extension test in `tests/test_inputs.py` counts
  interval calculations and compares the resulting context with an uncached build.
  The coordinator captures tariff state on the event loop and sends detached
  forecast fields and metadata to an executor job for full-source validation.
  Capture and comparison omit unused provider metadata at the source and within
  rows, including read-only diagnostic objects. Every forecast row, time-map
  key, and provider alias order is retained, including in dictionary and list
  subclasses. Malformed prices that cannot be copied or faithfully compared leave
  gaps in the planner feed. A provider value that raises during comparison
  invalidates the previous tariff snapshot so the refresh can sample it again.
  Prices outside the finite float range invalidate declared tariff intervals
  and leave missing values in ordered or timestamped inferred forecasts.
  In timestamped inferred forecasts, an invalid price retains its slot as a
  gap when other usable timestamped prices remain. A valid row at the same
  timestamp supplies the price. When several valid rows share an instant,
  the planning grid and inferred tariff boundaries use the last valid price
  in source order. `tests/test_forecasts.py` checks both price orders across
  equivalent UTC and local timestamps.
  The refresh checks that tariff States are still current before sampling and drops
  overrides that expired during parsing. Tariff snapshot capture, state listeners,
  and the refresh fingerprint share the same source metadata and row field filters.
  Listener and fingerprint regressions cover added, removed, and changed issue
  timestamps, keyed prices, alias precedence, and forecast container types when
  the scalar price stays unchanged. Timestamp keys preserve their type in the
  fingerprint. Native prices with an unsupported scalar type bypass the
  shortcut even when JSON would encode them as the previous price. Oversized
  scalars or combined field counts also bypass the shortcut. The full source
  still reaches the parser.
  Updates to unused provider diagnostics keep
  an in-flight refresh eligible when the timestamp and payload evidence used for
  decisions remain current. Generation changes during input preparation invalidate the
  fingerprint shortcut. Tariff lists and timestamp maps beyond the fingerprint's row or
  nesting limits bypass the shortcut so an updated row on a retained State is resampled.
  A tariff change during input preparation also invalidates the reusable fingerprint
  for the newly sampled plan. A price State crossing its freshness threshold
  changes the fingerprint even within the same planning interval.
  Exact tariff comparisons run at worker, Store admission and dispatch
  boundaries. The worker shares the bounded fingerprint snapshot when the
  source matches exactly. Datetimes with provider-specific timezones go through
  the full input capture and validation (`tests/test_inputs.py`).
  `tests/test_coordinator.py` counts cold, skipped and
  forced refresh checks through the real Planner Store and covers mutations
  during fallback notification and save acknowledgement.
  Supersession
  during preparation, planning, or persistence keeps the last published plan,
  calendar, retained schedule, and dry-run readiness credit. The candidate and
  operational updates share one acknowledged write before publication. A
  tracked flush promotes only the admitted plan; restart ignores an interrupted
  proposal and retains independent device confirmations. Publication rechecks
  the captured mapping, entry options, and tariff payload after the save. This
  includes option changes before the update listener runs and nested tariff
  changes without a Home Assistant state event. Payload checks distinguish value
  types, key order that selects between aliases, and repeated local times with different
  UTC offsets. Publication and dispatch also recheck elapsed tariff freshness against
  the time the price was sampled. Export Limit tracks the provider's issue time
  independently of the Home Assistant State timestamp, including when deciding
  whether to reuse an earlier plan. Exact duplicates in
  inferred tariff rows count once toward the boundary limit. Preflight and Climate Resume require fresh
  results. Home Assistant retries setup if the first plan is superseded.
  The retiring coordinator drains its work and preserves saved arming,
  ownership, and startup recovery for that retry.
  An existing entry queues a serialized replacement even if Core is busy and
  reuses a direct refresh already waiting on Core.
  Active plans and dry-run plans awaiting Export Limit reconciliation skip
  the production-readiness discovery pass.
  Deferred automation rechecks its captured mapping and tariff after provisional
  ownership persistence. Stale EV, HVAC, and Enphase acquisitions retire their
  unsent intent without charging a command attempt or pausing the control area.
  HVAC rechecks plan authority, its execution window, the manual-hold helper and
  production controls at its first actuator command, after the command-intent
  save and scheduler guard. Runtime tests cover expiry, a new hold, and disarming
  during either the provisional ownership save or the command-intent save. An
  unsent rejection keeps earlier ownership without charging an attempt or
  pausing climate control.
  Scheduled EV starts and Enphase Profile commands also recheck the execution
  window, production arming, and applicable control pauses after provisional
  persistence. Unsent denials return provisional ownership and are recorded
  without consuming a command attempt or starting a new backoff.
  Scheduled EV starts recheck shared household headroom after saving the
  reservation and before each cap or start write. `tests/test_control_runtime.py`
  raises another EV's measured load during persistence and cap confirmation,
  then verifies that the charger stays off and its earlier reservation, ownership
  and deadline are preserved. A confirmation of an earlier lower cap can also
  reduce the provisional reservation. A start that needs more capacity waits
  for a fresh reservation before dispatch.
  Automatic EV starts also return their provisional reservation and spending
  state if cap validation fails or the lease expires before any write. The
  same rollback runs if provisional persistence raises or is cancelled before
  dispatch. Independent charger draw and earlier ownership remain protected.
  The earlier allocation deadline, reservation, and spending record survive
  a successful cap rollback that leaves an existing charge running. An
  observed provisional cap cannot increase that earlier reservation after
  confirmed compensation. Accounting uses the original charger's current
  cap and independently measured draw, including across a charger remap. An
  uncertain start keeps its conservative load reservation and the earlier
  available recovery deadline.
  Restoration and safety stops use their own authorization checks.
  Charge Now pins its completed refresh context and rechecks that context,
  its generation, and teardown under the command lock, after provisional
  persistence, and before each start dispatch or retry. It also checks that
  the selected charger, vehicle inputs and capacity settings still match
  those used for the refresh. The dispatch guard
  rechecks the selected vehicle's connection, state of charge and target, even
  when a small change falls below the refresh threshold. It also rechecks the
  EV pause and shared household reservation headroom. A stale unsent
  command restores its reservation and ownership in one acknowledged write.
  Failed provisional writes also restore the previous reservation and ownership.
  A power-limit confirmation must match the requested setpoint, and a retry
  rechecks that limit before starting. Positive charging confirmation also
  requires the mapped native and physical cap to remain valid after dispatch.
  Native Number readback can confirm the exact requested setpoint through an
  unattributed provider poll or a service-linked context. Explicit competing
  attribution or a changed setting or metadata invalidates the queued start.
  A rejected start preserves the allocation deadline of a charge it leaves
  running. Number-only rollback can preserve that charge when restoring the
  prior cap cannot increase active draw. It verifies the native unit, bounds
  and step before the rollback and again on readback. Compensation leaves a
  newer valid manual power limit in place when the numeric setting changes in
  the confirmed unit. `tests/test_ev_adapter.py` covers changing limit metadata
  during rollback, including failed stop confirmation.
  Invalid limit metadata requires a confirmed stop or retained recovery
  capacity after a command was sent. If the cap metadata becomes invalid
  before the first write, Charge Now releases only its unsent reservation.
  Lease expiry before an actual cap write also preserves an existing charge and
  its setpoint. After a guarded start fails following a cap write, a compensating
  stop requires mapped charging feedback. A confirmed stop releases grid capacity
  and ends the lease. Planner restores or verifies supersession of the saved
  native cap before clearing its ownership. Delayed or rejected cap restoration
  preserves the baseline for recovery. Unconfirmed stops retain a bounded
  recovery deadline.
  An increase in the observed EV reservation invalidates the generation
  immediately, while its persistence still waits for command authority.
  Rollback preserves higher capacity supported by a live charger limit or
  measured draw and releases the capacity requested only by the rejected start.
  A rejected first start records independently observed draw or the running
  charger's cap as external capacity. The reservation grants no stop authority.
  An idle setpoint alone does not reserve capacity, and a confirmed stop clears
  provisional capacity even after higher power feedback or a failed native
  cap restoration. The original cap remains available for recovery. The listener for
  unchanged reports starts when external capacity is persisted and stops when
  the reservation clears. An unchanged positive power report advances the
  stop-evidence timestamp through the coalesced Store worker without requesting a refresh. A disconnect
  invalidates cap-only evidence, while measured draw retains capacity until
  independent feedback confirms the stop. Setup and reload continue observing
  the original charger and preserve supported cap increases. A recent positive
  reading with an invalid source timestamp can increase reserved capacity and
  invalidate earlier stop evidence using its Home Assistant receipt time.
  Stops and cap reductions require verified sample timing. A Home Assistant
  clock rollback preserves historical load for dispute recovery. Setup saves
  the invalidation before planning, and a disputed proof cannot renew a cap
  command from the invalid clock epoch.
  New external reservations persist their original charger controls and stop
  inputs across a reload. A replacement charger cannot consume that capacity
  or retire it by stopping. Fresh reports from the original charger still
  release its reservation. Existing external records without saved topology
  stay reserved during passive monitoring and retain their explicit recovery path.
  External capacity with a saved mapping keeps its observed high-water mark
  across reloads and later reports. Setup samples the original charger's
  current feedback before its first refresh and again when listeners attach.
  A repeated report can increase capacity when its evidence first becomes
  usable. The configured charger rate
  does not add capacity to that record, and a new cap only increases it with
  evidence of active charging. A connection, switch, or charging transition on
  the original mapping rechecks a limit that was reported while idle. The
  original connection, native limit bounds, voltage and
  phases travel with a new external reservation. If the original limit settings
  are unavailable, measured draw can still increase the saved capacity.
  Planner captures the connection mapping and native-limit settings when it
  acquires EV ownership, so releasing that ownership after a charger remap
  preserves the original charger's capacity evidence.
  A first start that is rejected across a remap also preserves the original
  charger's measured draw or active native cap, using the voltage and phase
  settings from preparation. Runtime tests cover remaps before and after a
  native limit write and confirm that only the original charger can release
  the retained capacity through stopped feedback.
  Runtime tests cover a queued higher limit followed by unavailable feedback
  during Charge Now preparation and verify that older events cannot undo a
  newer confirmed reduction or stop.
  Export Limit planning and retained ownership sample the
  validated rows using the current clock and live gateway feedback. Retained HVAC
  cycles reuse the current input build's import forecast on the original grid. Boundary and slot-price
  readers share row extraction and UTC normalization while retaining their price-key
  and unit precedence. Secondary PV must contain usable timestamps in the supported
  UTC range before its values can fill forecast gaps. Each grid samples weather for
  its own slot coverage. The EV optimizer checks gap eligibility for adaptive
  charging, calculates emergency exposure for premium-price slots, and shares
  delivery projections when the effective rates agree. Candidate ranking and the
  selected schedule share the conservative delivery projection. Execution records new
  calendar confirmations without normalizing history after each no-op evaluation,
  including skipped outcomes audited while charging is already confirmed.
  Equivalent old and new feedback renders one observation. Repeated observations
  reuse a verified no-op merge while the saved history and rendered windows
  still match. Window boundaries, history expiry and backward clock changes
  recheck the merge. Changed history queues a Store flush, and one task flushes
  any changes that arrive while it is running. If the Store raises a save
  exception, the next matching feedback event or teardown drain can retry
  without repeating the history merge or creating a retry loop.
  Calendar history compares only confirmed windows with the same start when
  reconciling a running phase. A scoped EV feedback fixture with 1,000 archived
  confirmations, one running charge, and 288 future tariff windows keeps the
  same records while reducing running-window comparisons from 83,233 to one
  (`tests/test_calendar_history.py`).
  Expired provisional windows also skip confirmed-history matching. A delayed
  feedback fixture with 288 expired windows and 1,000 archived confirmations
  reduces those comparisons from 288,000 to zero.
- Export Limit preflight bounds the detached tariff cache by container size,
  total fields, nesting depth and scalar size. Oversized payloads still undergo
  complete validation, including malformed tail rows. An oversized payload
  clears the previous cache and a subsequent smaller payload can populate it
  again (`tests/test_export_limit.py`).
  Regressions are in `tests/test_coordinator.py`, `tests/test_refresh_timing.py`,
  `tests/test_inputs.py`, and `tests/test_ev_optimization.py`.
- Forecast parsing checks each cadence alias against the representable range
  and uses the first valid alias. An invalid canonical spelling can fall back
  to another spelling of the same field, as covered by
  `pv_cadence_spelling_fallback.json`. Cadence below datetime resolution is skipped
  for both ordered and timestamped forecasts. The parser uses durations for
  timestamped rows and ordered energy buckets with a declared cadence.
  `pv_ordered_half_hour_energy.json` checks that each 1 kWh bucket produces
  2 kW for half an hour. `tests/test_forecasts.py` covers these cases and empty payloads. The live-schema
  fixtures `pv_oversized_cadence.json` and `pv_cadence_alias_fallback.json` cover
  timestamped payloads with an oversized cadence and with a valid secondary alias.
  `pv_cadence_end_out_of_range.json` verifies that timestamped cadence also fits
  from the latest source timestamp before Planner uses it as coverage evidence.
  `amber_declared_cadence_end_out_of_range.json` exercises the same alias
  selection for native rows with explicit ends.
- The Energy Planner service contains a flat device list: one planner device with
  shared controls and one device per tracked vehicle. For Enphase EV chargers,
  dedicated and shared vehicle devices expose persistent charging modes and
  seven decision sensors. Source integrations retain their telemetry entities.
  `vehicle_entities.py`, `ev_modes.py`, `enphase_charger.py`, `ai_projection.py`
  and `ev_adapter.py` implement selection, forecast allocation, native mode
  ownership, AI windows and restart confirmation. See [EV scheduling](ev-scheduling.md),
  `tests/test_ev_modes.py`, `tests/test_vehicle_status.py`, `tests/test_native_mode.py`
  and the restart and native-mode fixtures in `tests/fixtures/enphase_charger/`.
  `tests/test_ai_green_windows.py` covers AI ownership and expiry.
  `tests/test_ev_mode_safety.py` verifies Off and manual current changes.
  `tests/test_enphase_dispatch.py` checks the native mode, current target and
  shared reservations again after the Enphase current change. It also covers
  immediate stops after unconfirmed Manual commands and retained recovery
  when a stop fails. `tests/test_ev_mode_planning.py` and
  `tests/test_ai_green_windows.py` verify minimum EV dwell during local Green
  planning, dispatch and provider outages.
  `tests/test_vehicle_runtime.py` checks damaged preferences and recovery.
  Setup migrates vehicle subentries into entry data with stable
  profile IDs and removes stale vehicle devices after profile removal. Repeated
  migration and setup retain device IDs and user names
  (`tests/test_device_registry_runtime.py`, `tests/test_vehicles.py`).
- **Configure** offers Planner settings, Advanced settings, Climate rooms and
  airflow, and the applicable vehicle editors. Settings use collapsible input
  and policy sections. Existing legacy input mappings
  and vehicle profiles migrate to main-entry data during setup. Ready-by-only
  updates still replan without a configuration reload or control handoff. Options
  saves also migrate pending subentries when the integration is disabled, so
  the first later setup cannot undo profile edits or resurrect removed profiles
  (`tests/test_vehicle_options_runtime.py`).
- Automatic control is the sole master intent switch. It remains on while
  startup safety temporarily disarms production command authority; Armed and
  the stable active/recovery/review Mode sensor expose actual lifecycle state. Separate Climate control,
  EV control, and Enphase control switches select the participating areas and
  appear with Automatic control in the device's Controls section. A
  device-off transition while armed restores only that asset and fails without
  changing the selector if restoration is incomplete; device-on transitions pass
  preflight before execution while unaffected controls remain armed. The former planner, dry-run, and legacy
  `*_control_enabled` switch entities remain removed. Runtime option updates
  request replanning without reloading the config entry, and Docker smoke
  coverage exercises switches and buttons through Home Assistant Core service
  calls.
- Config flow validation checks mapped entity IDs, expected domains, compatible
  units where exposed, entity availability, and configured service availability
  without issuing commands. The user must provide mapped people/entities rather
  than receiving environment-specific person defaults in production Python.
  Central settings validation enforces coherent device constraints and supported
  unique priority-weight tokens before configuration values reach the planner.
  Opportunistic charging and opt-in lowest-cost daylight charging are configured centrally;
  ready-by belongs to each tracked vehicle when profiles are enabled. Legacy EV
  mappings require SOC, charging feedback, and the authoritative target SOC entity.
  Shared-charger setup accepts connection and charging feedback before the first
  vehicle profile is added. Retired number, time, and switch entities, the duplicate
  keep-charger-on switch, the fixed-duration pause buttons, the manual EV
  start/stop buttons, and the connected helper are removed from the entity
  registry during setup. Keep charger on remains editable in EV settings and
  arbitrary pauses remain available through the pause service.
- The planner builds a 24-hour, five-minute decision context and keeps compact
  plan, forecast, bounded action, AI, ownership, override, and outcome
  records.
- Published current-state and next-actions attributes are compact, JSON-friendly,
  and bounded so enum/datetime values are serialized and nested action evidence
  cannot exceed Recorder's state-attribute limit. Full bounded dry-run,
  forecast-health, and execution evidence remains available through diagnostics.
- Current state, Next actions, Decision summary, Plan health, Planning duration,
  Recovery, Current load forecast, and EV charging status keep concise Recorder
  history while publishing their detailed live attributes. Home Assistant state
  writes and Recorder serialization exercise retained history in
  `tests/test_next_actions_publication.py`. A synthetic Recorder database
  comparison covered the 27 entities available before battery export advice. See [Recorder history for planner
  status sensors](entity-publication.md#recorder-history-for-planner-status-sensors).
- Forecast safety weighting is calculated from source metadata where exposed
  and uses a conservative lower weight for point-sensor fallback. The weight
  remains internal to fail-closed control gates; user-facing attributes instead
  identify the limiting source, affected entities, temporal coverage, and
  corrective action so a fixed fallback weight is not presented as a measured
  probability.
- Weather uses the official hourly `weather.get_forecasts` response action,
  normalizes naive timestamps in Home Assistant's timezone before UTC alignment,
  and caches successful responses for the shorter of 15 minutes and the planning
  interval. Manual replans force a fetch. A failed fetch reuses cache only within
  forecast freshness, then tries legacy attributes and the current point value.
  Diagnostics expose fetch/cache status, age, source, coverage, and failure;
  canonical matching and Fahrenheit-to-Celsius conversion remain supported.
- Safety defaults are fail-closed: execution disabled, dry-run enabled, stale
  required inputs unsafe, non-finite numeric inputs rejected, and due actions
  revalidated before execution.
- Configurable grid import/export kW limits are represented as options and
  validated as hard constraints against normalized PV/load plus projected
  EV/HVAC flexible load.
- EV momentary command endpoints treat a service exception as an ambiguous
  outcome when charging feedback is available. The adapter waits through the
  configured confirmation window and accepts delayed matching feedback before
  attempting rollback, preventing an accepted Start command from being followed
  immediately by Stop solely because the provider response timed out.
- Native EV charger, Daikin HVAC, and Enphase profile adapters execute through
  mapped Home Assistant entities/services and support restore where configured.
- Native EV execution optionally confirms mapped charging-state feedback after
  start and stop commands. Confirmation is bounded by configurable timeout and
  retry limits; unavailable feedback and exhausted retries trigger an immediate
  compensating restore or safe-stop, preserve ownership if compensation fails,
  and are covered by adapter and executor tests. Manual commands persist the
  same outcome evidence and engage the EV control pause after device or
  confirmation failures. Subsequent starts honour that pause and the command
  cooldown, while manual and scheduled stops bypass failure backoff, command
  cooldowns, and daily caps for recovery. Safe-state ownership records the
  actual commanded entity and its complete EV actuator topology so legacy
  command takeovers cannot restore an unrelated charger control.
  Restore, automated safety-stop, and manual-stop paths use that persisted
  topology after EV mapping changes rather than clearing ownership through a
  replacement actuator. Command
  acceptance is tracked separately from proven-safe stop confirmation. A
  confirmed-off charger switch or confirmed rollback must prove the safe state;
  retired command helpers are never replayed during recovery. Failed automatic safety stops back off for ten minutes and stop
  after three attempts per rolling day. Dedicated command metadata preserves
  the backoff and retry block independently of shared pause updates and bounded
  audit retention. A compensating stop
  that does prove the safe state is recorded as a successful recovery and
  clears ownership and household capacity. Manual compensation follows the same
  success contract and creates the normal stop override, while unconfirmed owned
  stops retain ownership and capacity for recovery.
- Manual EV commands, scheduled execution, and explicit restoration are
  serialized by the coordinator. Regular planner-owned schedule stops use the
  same proven-safe release contract as synthetic safety stops, and unowned stop
  commands cannot create a restorable takeover baseline.
- Mapped EV charging feedback is an immediate coordinator input. While the
  master control is armed and EV control is enabled, a newly observed charging
  transition without a bounded in-flight planner-start expectation is stopped
  through the normal confirmed and audited EV command path. The same
  compensation runs when either control is enabled while charging is already
  active, covering chargers that default to immediate charging on plug-in. A
  failed or unconfirmed compensation remains pending and is checked every 30
  seconds, including through temporarily unknown or unavailable charging
  feedback, until inactive charging feedback is observed or control is disabled.
  Dispatched stop failures impose the existing persisted ten-minute EV backoff
  on both regular schedule stops and auto-start compensation. Repeated checks
  do not dispatch commands or consume allowance during backoff, even after
  reload or unrelated asset pause changes. First stops and explicit manual stops
  remain available. Confirmed safe stops acknowledge historical failures so an
  old audit row cannot revive backoff for a new episode. Releasing vehicle
  policy ends planner billing exposure without confirming a stop and therefore
  preserves failed-stop backoff. Regression evidence is in
  `tests/test_executor.py` and `tests/test_vehicles.py`.
  `ev_adapter.py` dispatches the first stop before waiting for confirmation when
  active charging feedback precedes the switch update. It rechecks the switch
  and connection before retrying. For these stops, Off must be accompanied by
  inactive charging or verified unplug feedback, including after compensation.
  Stopped `Finishing` feedback is accepted with Off. Unknown connection values
  cannot prove unplug, and confirmation allows time for the switch and charging
  feedback to update separately.
  `tests/test_ev_adapter.py` uses a virtual clock to cover the dispatch time
  with one and zero retries, feedback settling, unavailable readings, service
  failure, delayed compensation readback and session changes. `tests/test_executor.py` verifies that the
  auto-start compensation records the command and retains backoff on failure.
  Planner and manual starts establish that expectation immediately before the
  service boundary and retain it only when a start command may have taken effect,
  so their own feedback cannot be mistaken for an external auto-start while
  rejected or no-op starts cannot mask a later plug-in event.
  Delayed and recovered feedback beyond that one-shot expectation is recognized
  under the command lock only for the same owned and enabled charger, a current
  active healthy/degraded plan charging slot, and no EV pause or plan capacity
  issue. Ownership alone, an expired/future slot, a scheduled stop, unsafe plan,
  or changed actuator mapping still permits compensation. Control activation
  also preserves a just-issued owned start. No-command compensation outcomes
  do not emit interruption alerts. Regressions in `tests/test_coordinator.py`
  and `tests/test_executor.py` cover these paths, including repeated feedback
  recovery without stop/start churn.
- EV target SOC comes only from the required mapped vehicle sensor. Missing,
  unavailable, nonnumeric, or out-of-range target evidence blocks EV planning
  instead of substituting a planner-derived target. The live vehicle value is
  used directly and must remain within the physical 0% to 100% range. Stop-only
  schedules remain valid when current SOC already exceeds that target. The
  connected-state entity remains optional because charging feedback independently
  confirms commanded power delivery.
- The optional preconditioning policy keeps the charger control enabled after
  target SOC is reached while preserving manual-stop and execution safety-gate
  precedence. Only the actual after-target preconditioning action selects the
  control-state confirmation path, that path requires the persistent direct
  charger control rather than an optional start command, and the current slot
  reserves the full configured charger rate for grid and battery evaluation.
  EV settings validation and preflight reject keep-on without that persistent
  switch/input-boolean control.
  Keep-on also requires the authoritative target to be available and remain
  within configured SOC policy bounds, preventing an external vehicle target
  from bypassing the hard planner maximum.
- EV safety stops use direction-specific validation: unrelated unhealthy plan
  inputs cannot block an available charger switch from stopping.
  When unhealthy inputs, an observed disconnect, disabled EV control, or a hard
  grid-import violation leave EV power planner-owned or reserved, execution
  prioritizes one audited safety-stop attempt for that plan, retains its
  reservation after an uncertain outcome, and clears ownership only after
  success. Existing single- and cross-entry reservations are also re-evaluated
  against the strictest current household limit. A shared atomic shedding claim
  selects one loaded over-limit reservation for the confirmed safety-stop path,
  while other entries retain their reservations until that claim releases. An
  unloaded claimant relinquishes the claim without releasing its uncertain
  capacity, allowing a loaded EV to shed controllable load instead of either
  leaving a running charger behind a rejected continuation action or stopping
  every EV during concurrent evaluations.
- A failed loaded shedding claimant also releases only the atomic claim while
  retaining its uncertain capacity, allowing another loaded charger to attempt
  a confirmed stop. Continuous-charging allocation never returns a fragmented
  fallback; a contiguous partial window is explicitly marked infeasible. An
  explicitly forced current slot is the bounded exception: enabled below-threshold
  opportunistic charging may claim the current slot before the configured earliest
  start, while any remaining continuous window
  stays within the configured hours. Once charging feedback confirms an active
  continuous session, replanning may retain its current pre-window slot so
  forecast repricing cannot fragment it; the configured maximum import price
  remains authoritative. Daylight preference is evaluated from deterministic sunrise/sunset windows
  calculated from Home Assistant's configured location. It requires complete
  effective-cost evidence through sunset; continuous schedules fall back as a
  whole when daylight capacity is insufficient, while split schedules compare
  combined daylight/ready-by seed costs with the ordinary schedule and de-duplicate
  fallback slots. Seed costs never discard daylight before physical validation.
  Better target coverage and lower estimated effective cost take
  precedence over daylight; the physical optimiser uses daylight only after its
  readiness, dwell and economic comparison. Completed Recorder
  charging sessions of at least 30 minutes calibrate effective SOC gained per
  kWh from SOC gain, configured charger power, and active duration. At least 60
  minutes and 3% gain are required; the learned rate carries a 10% conservative
  margin and the configured 2% estimate is used only while history is insufficient.
- Multiple chargers are supported as separate named config entries. Entry-scoped
  storage isolates plans, history, production state, pauses, and audit records;
  services require `config_entry_id` when multiple runtimes are loaded. Each
  planner remains independent for cost optimization, while active EV commands
  share an atomic in-memory household grid-capacity reservation. Reservations
  are held through uncertain stop/rollback outcomes and released only after a
  confirmed stop or safe-state restoration. Observed disconnection triggers a
  confirmed stop instead of optimistically releasing capacity, preventing both
  reconnection races and two entries spending the same projected grid headroom.
  Manual starts use the latest committed decision projection, include their own
  charger load when it is not already represented, fail closed when that
  projection is unavailable, older than the planning interval, or unsafe, and
  participate in the same reservation lifecycle.
  Successful and uncertain manual starts preserve the original charger state
  for later safe-state restoration. Unavailable configured connection evidence
  blocks a start, and uncertain reservations remain protected across config-entry
  unload. The active reservation high-watermark is persisted independently of
  ownership and rehydrated before entry execution after restart; explicit
  releases are persisted as inactive. The provisional reservation and actuator
  topology are committed before the start service call, and reservation-only
  recovery requires a confirmed stop on that topology before another start.
  Each reservation stores its owner's
  configured import limit. Runtime option updates apply import-limit changes and
  reservation increases immediately, while an active reservation cannot shrink
  during later start/no-op actions or across an unclean restart and remains
  conservative until a confirmed stop. Cross-entry config validation prevents native or legacy EV
  charger controls, the same Daikin climate control, climate automation,
  climate zone, writable manual-override helper, or Enphase profile actuator
  from having two planners.
- Legacy global storage is eligible only for the first upgraded unnamed entry
  and is marked consumed after the entry-scoped store exists. Stable persistent
  notification IDs are suffixed with the config-entry ID so one planner cannot
  overwrite or dismiss another planner's alert.
- Startup manual-change classification in `coordinator.py` suppresses unattributed
  main/zone feedback before pending-command detection until HA is running.
  Explicit user attribution on the event or new state still interrupts pending
  commands and preserves the adjusted device, even with the scheduler guard on.
  Helper/service overrides and persisted holds remain effective. Regression
  evidence: startup HVAC tests in `tests/test_coordinator.py`, including target
  disappearance, parent-only contexts, and immediate post-startup detection.
- Manual Daikin or planner-owned zone changes create a temporary override,
  persist across restart, and release only HVAC ownership. An externally
  enabled manual-override helper uses the same configured timeout; legacy
  indefinite helper state is bounded during startup, and helper feedback from
  integration-created timed overrides is guarded.
- Availability loss/recovery for configured HVAC heads, zone climates and zone
  switches is health evidence, not manual intent or command confirmation.
  `coordinator.py` forces a health refresh and records `availability_feedback`
  before startup, ownership and pending-command classification. Missing states,
  unknown/unavailable modes and removed/recovered attributes cannot start or
  extend an override, toggle its helper or supersede restoration baselines.
  Explicitly attributed changes between concrete control attribute values and
  direct helper/service overrides retain priority; subsequent observed mode,
  target and zone changes keep existing protection. Recovery across a gap does
  not establish who changed settings. `tests/test_coordinator.py` covers released,
  owned, pending and restoring lifecycles during startup and normal operation,
  existing override preservation, all sentinel/missing states and concrete
  user/service evidence. A temporary classification snapshot of the last valid
  state also protects a recovery control change with a fresh user context,
  including mode-only and zone-power changes with unchanged target attributes.
  A fresh user context may first appear on failed or intermediate unavailable
  feedback and remain attached to the eventual control readback; it retains
  eligibility until actual control differences are observed on recovery.
  Inherited pre-outage/outage contexts and unchanged controls grant no manual
  authority. The snapshot is retired on first recovery and never supplies a
  device baseline or command confirmation. `tests/test_control_runtime.py`
  verifies real HA user contexts synchronously stop a pending adapter command
  for the head, zone climate and switch; diagnostics record `manual_recovery`.
  `tests/fixtures/climate_feedback/unavailable_recovery.json`
  replays the sanitized 28 October outage and independently classifies its later
  target change. Adapter/executor/zone regressions retain unavailable-target
  rejection, uncertain-command reconciliation and restoration retry safety.
  Required validation is `scripts/docker-validate.sh`; no live-device validation
  or attribution of the later target change is claimed.
- Automatic notifications are limited to conditions that normally require user
  action: broken required mappings/capabilities, failed safe-state restoration,
  infeasible EV readiness, and configured grid hard-limit conflicts. Explicitly
  pressing **Run safety check** or **Explain** always returns a notification,
  including successful safety checks. Successful restore operations, routine
  changes, and stale data remain silent. Stable IDs and content signatures
  deduplicate repeated alerts; the actionable plan-alert group can be disabled
  without changing plan health or fail-closed execution. User-provided reason
  fields are compacted and redacted before they can be shown. Persistent
  notification creation is queued until Home Assistant reaches its running
  state, after every integration has had a chance to load. Each stable ID keeps
  only its latest queued alert, and recovery dismissals cancel that alert before
  startup completes. Current plan evidence refreshes EV infeasibility diagnoses before
  execution, and disabled/review control retires obsolete EV interruption alerts.
  Confirmed EV stops, climate releases, and Export Limit restoration readback clear
  the matching restore warnings; pending or guarded restores do not. Full restoration
  clears all entry-scoped restore IDs. Compact device-scope failure metadata survives
  reloads independently of bounded audit history, so partial recovery retains only
  unresolved combined warnings. Failed notification dismissals retain empty cleanup scopes
  until acknowledged; refreshes retry cleanup and failed combined-warning updates without
  device commands. A dedicated lock prevents refresh retries from overwriting concurrent
  restoration failures. Startup grace, dry runs, disabled plans and muted fallback
  warnings preserve the current restore alert across retries. Resolved entry removal cleans up its own report and
  alert IDs. Reports published after startup supersede queued versions before they
  can replay. Regressions: `tests/test_notification_recovery.py`,
  `tests/test_notifications.py`, `tests/test_storage.py`, `tests/test_export_limit.py`,
  and `tests/test_storage_runtime.py`.
- Discovery records non-commanding capability evidence for EV, Daikin,
  Enphase, and the local AI service before active control is allowed.
- AI explanation and troubleshooting is on-demand, minimized, structured, and
  whitelisted. Explain calls its provider when requested. The AI Enabled entity was removed.
  The primary **Explain** button accepts only **No action
  needed** or one complete action anchored to a current planner issue/rejection
  target, including the affected configured entity or setting, problem, exact
  next step, expected benefit, and verification. Generic tuning suggestions are
  rejected. Expected no-action decisions, including the absence of a tariff
  window that is both worthwhile and thermally feasible for climate shifting,
  cannot be promoted to settings faults without specific input evidence. AI
  cannot call services, change settings, or bypass hard constraints. The result
  and pending state are published in **Next actions**
  attributes instead of a separate status entity. Home Assistant's AI Task
  structured-output schema is supplied to the provider. Pressing the button
  immediately publishes pending feedback, then replaces it with the accepted,
  rejected, or failed result; rejected results also remain visible across
  equivalent plan refreshes. The integration warns that provider
  integrations may independently log bounded prompts. Docker smoke coverage
  exercises a response-capable local AI advisor service through Home Assistant
  Core, waits for Explain's background task before replanning, and verifies
  accepted bounded advice and forecast metadata in Store after shutdown.
- The opt-in AI decision source uses a bounded schedule contract. It uses the Explain
  AI Task provider by default and accepts a separate scheduled provider.
  `tests/test_coordinator.py` checks retained charging feedback against the active session and deadline.
  `tests/test_control_runtime.py` and `tests/test_inputs.py` check synchronised EV load changes.
  `tests/test_ai_schedule.py` and `tests/test_ai_execution_edges.py` verify paired export periods,
  tariff changes and grid limits. `tests/test_storage.py` and `tests/test_diagnostics.py` cover bounded
  decision history and JSON export. See [AI decision mode](ai-decision-mode.md).
  `ai_schedule.py` builds the allowlisted input and
  validates the structured reply. The cost objective, observed power, forecast errors,
  anonymous thermal predictions, bounded prior windows and execution feedback are covered by
  `tests/test_ai_schedule.py`, `tests/test_inputs.py` and `tests/test_coordinator.py`.
  `tests/test_config_flow.py` and `tests/test_remaining_coverage.py` cover signed sensor
  selection and optional preflight behaviour.
  `ai_climate.py` compares shallow and deep preparation with normal operation, including
  peak energy, boundary temperatures, passive comfort duration and horizon costs.
  `climate_models.py` carries the resolved equipment setting and zone power into
  `climate_optimizer.py` for both examples and local validation. Closed rooms drift passively.
  `climate_learning.py` marks confirmed preparation targets and transitions to coast. `tests/test_climate_engine.py`
  covers both directions, drift, compensated equipment settings, missing models, gaps and actual room outcomes.
  `tests/fixtures/ai_schedule/power_snapshot.json` covers source clocks and signed power.
  `tests/test_ai_schedule.py` checks the shared deadline, provider changes and rejection reset.
  `ai_projection.py` independently projects
  explicit actions through the same weather, device, and grid evidence used for
  local control. `ai_runtime.py` schedules single requests and tracks decision
  expiry. `ai_ownership.py` records end conditions before dispatch and retains
  local release when the provider is unavailable. The coordinator and executor
  fence pending work during provider or source changes while preserving existing
  approval. `tests/test_ai_schedule.py` covers the Core AI Task helper with a fake
  provider, malformed responses, shared load, pending refresh, evidence expiry,
  export closeout timing, and durable release. The Docker smoke exercises the
  native AI Task helper through a fake entity and verifies a published EV intent.
  `tests/fixtures/ai_schedule/mixed_site.json` replays all four control areas
  on shared forecast inputs and checks rejection when retained charger load
  exceeds the household limit. `tests/test_ai_comparison.py` checks the
  results recorded in the [offline comparison](ai-decision-comparison.md) for
  favorable tariffs, poor tariff data, provider outage, and explicit no action.
  The tariff fingerprint covers the field depth supported by the detached input
  snapshot and skips reuse when a provider timestamp cannot be serialized.
  `tests/test_export_limit.py` verifies that Recovery requests one AI schedule
  after an export cooldown clears with either direct or nested tariff rows and
  only arms after validation. The nested and uncacheable convenience forecast
  shapes also pass the live-schema validator. A raw fingerprint failure skips
  refresh reuse and AI identifies the input using validated tariff evidence.
  The startup recovery tests use Home Assistant's built-in
  `EntityStateAttribute.UNIT_OF_MEASUREMENT` keys on both Amber tariffs.
  AI requests and re-arms with those keys whether it uses the raw tariff
  fingerprint or falls back to validated rows.
  After startup, a ready AI reply triggers immediate validation using the normal
  weather cache. `tests/test_export_limit.py` verifies that Planner accepts a
  reply with still-fresh weather and withholds authority if a forecast refresh
  is due and returns changed evidence.
  The same coverage verifies that a rejected reply leaves fresh cached weather
  in place and that a routine state event preserves an accepted schedule only
  when the decision evidence is unchanged.
  EV capacity refreshes use the exact measured load and retain the schedule
  for small reservation variations. The same tests cover a large change and
  several small changes that accumulate past the material-change threshold.
  `tests/test_ai_schedule.py` verifies that a locally rejected proposal loses
  authority and can be replaced on the next scheduled request.
  This also applies to an invalid reply caught during local decoding. Provider
  failures retain their separate retry backoff.
  A pending Export Limit reconciliation blocks AI requests. Once scheduling
  has started, missed slots are skipped during reconciliation or a provider outage. `tests/test_coordinator.py` and
  `tests/test_ai_schedule.py` verify that other eligible controls cannot start
  a partial request during reconciliation and planning resumes afterward.
  `tests/test_ai_schedule.py` also verifies that the request gives the model the
  same minimum Export Limit hold time as local validation and omits tariff
  intervals with insufficient remaining time, including with a custom limit.
  The same tests pass adjacent windows through schedule decoding and projection
  to verify the release gap, including when only one window can be selected.
  The owned-window regression also checks the gap from an existing release.
  Confirmed zero and disabled settings suppress redundant export windows, while
  an unrelated wattage is kept distinct from both settings in the request.
  Meter, solar and weather tests distinguish updated readings from unavailable sensors.
  With healthy inputs and unchanged eligibility, changes to Daikin power,
  measured thermostat or zone temperature, humidity, solar irradiance, battery
  or EV state of charge and routine weather conditions trigger local revalidation
  of the last published AI schedule. Small numeric changes accumulate against
  the last admitted reading. Battery reserve and EV target crossings, changed
  charge targets and changes in reading validity bypass the percentage threshold.
  A selected vehicle's charge updates invalidate in-flight charger commands and
  queue a local check even below the threshold, including when a command guard
  observes the new charge level before the event listener. Vehicle
  selection, connection, target and deadline changes prevent schedule reuse.
  Weather forecasts and severe or unrecognised conditions remain strict. Only finite, nonnegative irradiance readings
  in W/m² or W/m2 qualify. Unit changes, forecast rows and the irradiance forecast
  issue time remain part of the strict comparison. AI mode rechecks a reissued
  forecast even when the rows are unchanged because the issue time determines
  freshness. AI mode compares configured household and zone climate targets
  exactly, even when a target is shared with a meter or forecast sensor.
  A replacement request in progress or awaiting validation cannot
  displace that fallback when another reading arrives. The old revision retires,
  and the new revision needs a successful commit within the original schedule expiry.
  A live household meter sample can renew only the meter deadline before expiry.
  Tests in `tests/test_ai_schedule.py` exercise identical watts, changed watts,
  missing and late samples. `tests/test_binary_sensor.py` checks that Mode,
  Recovery and Armed skip duplicate reports while exposing availability and
  readiness changes.
  If a provider reply arrives while a price update is being checked, the local
  validation can finish. The reply must then pass its own validation and commit.
  If a reading interrupts this check, the coordinator retries once before
  reporting recovery. Repeated interruptions keep dispatch blocked and queue
  the normal follow-up refresh. A superseding measurement or temporary request
  failure during the check cannot grant authority before commit. Climate plans
  require unchanged thermostat targets, available measurements and matching
  eligibility. A confirmed export hold with no other eligible provider controls
  can ignore unrelated room observations.
  See `tests/test_ai_schedule.py` and `tests/test_export_limit.py`.
  Export holds require confirmed zero watts for negative blocks or a disabled limit for nonnegative blocks. Changing policy ends reuse.
  The AI request tests verify independent heating and cooling readiness and continued export eligibility.
  The Decision source settings tests cover a 15-minute default and whole minutes from 1 to 240.
  The routine temperature replay in `tests/test_export_limit.py` verifies sensor updates and Replan
  cannot advance the timer. AI boundaries bypass the ordinary sensor debounce in `coordinator.py`.
  `test_ai_timer_renews_without_sensor_activity` covers automatic renewal and a deadline
  crossed during publication. Reconciliation defers requests without scheduling a busy loop.
  The market-change regression checks withdrawal of the old revision, new
  projection, expiry limits and rejection above the EV price cap.
  The cooldown regression verifies that adding export eligibility alone keeps
  existing authority and requests a replacement, while losing eligibility revokes it.
  `tests/test_inputs.py` checks that mutable provider objects in tariff point,
  row, or confidence data cannot grant AI authority.
  Recovery rejects replies after a same-State change to a native price,
  the units of a point price, or the export forecast's issue time. It also rejects replies when a cacheable tariff
  changes between fingerprinting and input capture while another tariff uses
  the fallback. Next actions reports the affected tariff entity, canonical
  field, native type, and failure reason. `tests/test_export_limit.py` also
  verifies that Next actions reports disabled planning and that export
  preflight rejects unreadable tariff issue times while still using valid native rows beside an unreadable convenience
  forecast. `tests/test_ai_schedule.py` verifies distinct admission
  reasons for an unavailable fingerprint, no eligible controls, an expired
  forecast window, and a stopped scheduler.
  See [AI decision mode](ai-decision-mode.md).
- Replay fixtures cover stale inputs, battery floor rejection, EV infeasible
  ready-by evidence, negative-price EV scheduling, HVAC occupancy/manual
  override rules, bounded helper overrides, opt-in away preconditioning, and
  Enphase holds.
- Executable live-schema fixtures cover representative Amber price, external
  PV, and optional weather payload shapes through `scripts/validate-live-schema-fixture.py`,
  so sanitized real Home Assistant exports can be validated outside pytest.
  `scripts/export-real-live-schema.sh` wraps the required real export set, and
  `scripts/export-live-schema-fixture.py` can export individual Home Assistant
  state/service payloads into that fixture format using operator-supplied URL
  and token values, with built-in and operator-specified key redaction plus an
  optional pre-write parser validation gate. The validator also has a
  `ha-energy-planner-v1-real` profile that reports missing required real-export
  fixture names, mismatched fixture kind/value-kind metadata, and missing
  exported source entity metadata before full live-schema completion is
  claimed.
- Executable real-history fixtures cover Recorder-style EV charge calibration,
  Daikin thermal-model replay, and rolling-origin external-PV forecast accuracy
  through `scripts/validate-real-history-fixture.py`. Forecast evidence is
  matched by issue/valid time, reports MAE and RMSE for near/day/long lead-time
  buckets, and must outperform a no-lookahead persistence baseline.
  `scripts/export-real-history-fixtures.sh` wraps sanitized Home Assistant
  history export for the required `real_ev_charge_calibration`,
  `real_daikin_thermal_history` and `real_pv_forecast_accuracy` fixtures, and the
  `ha-energy-planner-history-v1-real` profile verifies exported source entity
  metadata before real-history completion is claimed.
- Forecast parsing retains uncovered horizon slots as missing values and never
  extrapolates the final bucket. Per-input evidence reports first/last
  timestamps, total and continuous coverage, and leading/internal/trailing
  gaps. Continuous coverage is healthy at 12 hours, degraded from 8 to under
  12 hours, and unsafe below 8 hours; thresholds are capped by deliberately
  shorter configured horizons. Degraded inputs remain action-ineligible under
  the planner's existing healthy-input action gate.
- Solcast `pv_estimate`, `pv_estimate10`, and `pv_estimate90` interval fields retain their kW semantics independently of the daily sensor's kWh unit. Explicit interval units and inherited power units take precedence, and generic energy buckets still convert by duration. Calibration model version 4 and versioned training snapshots prevent pre-correction samples from biasing corrected forecasts; unversioned snapshots cannot repopulate the reset model. `tests/test_forecast_calibration.py` covers upgrade invalidation and fresh retraining. `tests/test_forecasts.py` exercises a sanitised live-shaped fixture in `tests/fixtures/solcast_daily_power.json`.
- A second optional PV entity supports timestamp-safe Solcast Today/Tomorrow
  stitching across midnight and daylight-saving changes. Secondary series must
  expose timezone-aware timestamps; untimestamped and naive timestamps are
  diagnosed and rejected, and secondary slots are excluded from calibration
  until per-slot issue-time provenance is retained. Required Amber and PV point
  values cannot satisfy forecast coverage. Household load uses the built-in
  Recorder model and never accepts a legacy forecast entity as measured input.
- `scripts/export-real-validation-bundle.sh` runs both real export wrappers and
  enforces the dependency-free core live-schema and Recorder-history profiles.
  Its `--validate-only` mode checks already exported
  `real_*.json` fixtures without calling Home Assistant again.
- Docker Home Assistant validation is available through
  `scripts/docker-validate.sh`, `scripts/docker-ha-smoke.sh`, and
  `docker compose`. The full validation gate runs compile and Ruff checks, Dockerized
  pytest, replay fixtures, live-schema validation, real-history validation, Home Assistant
  `check_config`, and the smoke test in one repeatable sequence. The smoke harness
  coalesces queued coordinator refreshes, waits for background execution, and
  stops Home Assistant on an explicit completion marker instead of consuming its
  full failure timeout. Pull-request CI classifies changed paths with
  `scripts/select_ci_checks.py`, runs only the affected expensive jobs, and
  fails safe to the full CI set for an unclassified trigger path.
  Behavioral changes also run real runtime contracts and smoke tests on the Marketplace
  minimum/pinned HA 2026.12.0 and current stable. The release tools test checks
  the Marketplace minimum and Docker defaults. Documentation-only
  changes retain scoped quality checks. `scripts/docker-validate.sh` remains the
  complete local gate including minimum/pinned runtime contracts and package smoke.
  CI pins Ubuntu 26.04 and Node 24 artifact uploads. Smoke runs export synthetic
  console and classified warning evidence on success and failure; unexpected
  warnings, errors and slow state writes fail the smoke gate. Its weather fixture
  uses a deterministic real weather entity, and the thermostat has saved target
  evidence. Pytest treats warnings as errors, with exact test-only exceptions for
  two upstream Home Assistant HTTP/aiohttp messages. Codecov uploads the generated
  coverage and test-result reports without automatic collection plugins or host
  report searching. Reporting checks out its trusted workflow revision with
  credential persistence disabled, then fetches and indexes the producer's paths
  without checking out producer code. This preserves exact tracked-file network
  matching while test execution remains uncredentialed. The inline report
  validator uses isolated Python imports to prevent producer-module execution.
  Coverage paths remain relative across Docker and reporting checkouts, verified by
  `tests/test_ci_coverage_paths.py`.
  [Validation warnings](validation-warnings.md) records the
  remaining upstream/environment ownership and removal criteria.
  `scripts/report-smoke-warnings.py` and `tests/scripts/test_smoke_warnings.py`
  verify exact known-message classification, new diagnostic rejection, failure
  status preservation and export of only the synthetic console/report files.
  Calendar/next-actions rendering bounds evidence traversal before conversion,
  reuses common EV action presentation within one read and indexes archived
  identifiers without shortening confirmed history. Each calendar build resolves
  the live entity mapping and control options once. Regression tests in
  `tests/test_calendar.py`, `tests/test_calendar_history.py` and
  `tests/test_sensor.py` cover fragmented full-horizon schedules, metadata
  freshness, retained history and discarded evidence branches.
  Coverage instruments branches by default and enforces exactly 100% statement
  and branch coverage with `scripts/check_coverage.py`, comparing raw counts without
  rounding or a branch gap allowance. Codecov project and patch checks require 100%
  with zero threshold. The smoke test
  now verifies coordinator refresh, entity
  registry entries, the Armed/Mode/Current state/Next actions/Plan calendar surface,
  Automatic control and its three device selectors, device registry registration, persisted active plan, discovery storage,
  forecast snapshot training slots sourced from Home Assistant PV template
  attributes and the persisted built-in household-load model, Amber cent/kWh forecast attributes reflected in compact plan
  previews, official hourly Weather service forecasts reflected in compact plan previews,
  PV forecast calibration updated from a time-aligned observed-power entity,
  built-in load health/evidence stored without raw history, HVAC thermal-model state updated from Home Assistant climate and
  power entity samples, Recorder import metadata, and compact EV charge-rate
  calibration state. It also verifies
  bounded forecast-snapshot action metadata for the active EV schedule with
  runtime ready-by override, an active EV schedule allocated to a negative
  import-price slot, and an Enphase arbitrage action backed by deterministic
  forecast evidence. It also verifies
  real HA service invocation for manual HVAC override plus restore-safe-state,
  active-mode occupied HVAC preconditioning before an expensive period with
  automation suppression and restoration, an active-mode occupied
  expensive-period HVAC automation suppression and restoration path, and an
  active-mode HVAC away-off execution path against a Home Assistant
  `generic_thermostat`. It also runs the `set_ev_ready_by`
  service through Home Assistant Core and verifies the normalized runtime value
  updates Energy Planner's native ready-by setting during active scheduling, a
  direct active-mode EV charger execution path against local Home Assistant
  controls, an active-mode Enphase arbitrage profile takeover against a local
  `input_select`, an active-mode Enphase restore-to-AI profile action when
  arbitrage value drops below threshold, active-mode Enphase command-cooldown
  rejection for a repeated arbitrage opportunity, final safe-state restoration,
  replan and restore execution through Home Assistant Core, confirmation that a
  successful restore does not emit a persistent notification,
  migration away from the enabled/dry-run/AI-enabled switches, an on-demand
  no-action AI explanation from a response-capable Home Assistant service, and
  verifies the
  `export_diagnostics` response payload plus token/address redaction through
  an HA automation `response_variable`.
  Restore-safe-state validation includes live EV helper restoration, mapped HVAC
  automation restoration, and mapped Enphase profile restoration to the
  configured AI profile. Active-mode price/control coverage also asserts an
  ordered multi-cycle Enphase sequence: low-value restore to AI, high-value
  arbitrage takeover, restore, a second high-value takeover, second restore,
  and command-cooldown rejection for a repeated arbitrage opportunity.
- Forecast normalization parses common forecast/list attributes, nested
  prediction wrappers, timestamp-keyed forecast maps, canonical camelCase key
  variants, item-level units, and state-level units for Amber import/export,
  external PV entities and measured household load, including cent-to-dollar
  price and W/kW/MW power normalization, plus weather forecast temperature attributes, with
  point-sensor fallback. Optional point-sensor power inputs used for forecast
  calibration and the HVAC thermal model use the same W/kW/MW normalization.
  Complete source evidence is normalized before selecting the published tariff
  horizon; historical prefixes cannot hide current intervals or invalid native
  interval metadata. Slot sampling uses binary searches on normalized points.
  Representative integration-specific Amber, external PV, and weather schemas are covered by
  executable live-schema fixtures and the real-export validator profiles.
- Compact external-PV forecast calibration is implemented. It records due PV
  forecasts only when a separately configured measured-power observation is
  timestamp-aligned, deduplicates forecast targets and lead-time buckets, and
  retains a bounded sample window with diverse forecast horizons. Independent
  robust bounded factors are trained per 30-minute lead-time bucket and enabled
  only when that bucket improves a later holdout set spanning enough distinct
  observations and time; near-term evidence cannot alter day-ahead slots.
  Forecast entities are never used as
  actuals, overdue slots are not paired to a current reading, and non-finite
  persisted factors and sample values are ignored. Obsolete external-load
  calibration is discarded. A per-entry index reuses valid times from retained
  snapshots and searches within the observation window. Regression coverage
  verifies that replaced snapshot rows can still backfill a new lead bucket and
  expired index entries are dropped while PV observations are unavailable.
- Built-in household-load forecasting is implemented in
  `custom_components/ha_energy_planner/load_forecast.py` and trained through
  `recorder_import.py`. Training queries the last 10 completed local
  calendar days, excluding DST transition days from scoring. The planner stores
  up to 1,344 cleaned 15-minute kW averages locally with the model. When
  the normal window has less than 80% usable history, training selects
  the shortest extension of up to four preceding cached days that reaches
  80%. If the cache adds a partial first day and no extension meets 80%,
  the nine complete calendar days can qualify independently under the same
  gates. DST transition days remain unscored. Internal outages still count. Both newest eligible validation days
  must contribute comparisons. When their combined sample count falls short
  of 144, include whole earlier validation days in reverse order. Extend
  into matching cached history up to 14 days if still short, including when
  the first validation day needs more prior training. A missing previous-day
  comparison cannot be replaced with an older date. Check unrounded errors
  and conservative coverage before supplementing a qualifying window and on the final model. No additional Recorder query
  is needed. See `test_outage_recovery_scores_extended_history_only_with_fresh_evidence`.
  When Recorder purges the start of the window, only intervals wholly
  before the earliest load, EV or HVAC observation can be restored.
  Reuse requires matching
  sources, units, timezone and model contract. To score cached intervals,
  yesterday must be a non-transition day with at least 80% usable intervals
  from Recorder alone. Recorder-only training retains its existing gates.
  Empty queries preserve matching history in the window without scoring it.
  Only dates contributing cached intervals count as cached days.
  Recorder observations always win.
  The cache cannot fill outages or bypass coverage, validation or expiry checks.
  The Current load forecast sensor and diagnostics expose `last_training_history`
  with the latest attempt's coverage fraction, usable and expected interval
  counts, cached days and the main reason for each rejected Recorder interval
  on eligible full dates. A partial first day without a restored prefix is
  omitted from the normal window. When an extension starts before that day,
  its missing intervals count against coverage like any other internal gap. The reported reasons cover unavailable inputs and EV charging
  (load unavailable, EV charging, EV unknown or HVAC unknown). Missing records
  and gaps in cached days may have no attributable reason. A rejected attempt
  updates this evidence separately from the retained model's training time.
  After a quality rejection, the next refresh after local midnight can retrain
  as soon as a new day is available. Recorder errors retain the normal backoff.
  Tests live in `tests/test_load_forecast.py` and `tests/test_recorder_import.py`.
  Known EV-charging intervals are excluded, aligned HVAC power is subtracted
  and clamped at zero, and unknown cleaning intervals are not admitted as
  clean observations. A configured EV or HVAC source with no Recorder events
  counts as unknown throughout that chunk. Robust clock-time
  medians are blended with weekday/weekend evidence using `n / (n + 3)`.
  Expected and conservative profiles require three observations per bucket;
  only gaps of at most 30 minutes are interpolated. A bounded recent-load
  correction fades to neutral over two hours, and UTC planning slots are mapped
  through timezone-aware local timestamps for DST folds and gaps.
- A configurable `household_load_outage_grace_minutes` (default 360, range
  0–1440) permits a known `unknown`/`unavailable` transition or stale source sample to use a ready,
  quality-approved, current, complete model that still matches the mapped
  entity and timezone. The degraded path omits current-load correction, uses
  the conservative upper series, caps load confidence at 0.65, and records
  outage age, grace, model age, and correction state. Missing/non-numeric
  entities, model mismatch, stale or incomplete models, and elapsed grace fail
  closed. A persisted continuous-outage timestamp survives sentinel changes,
  non-numeric interludes, reloads, and restarts. Missing or non-numeric evidence
  makes the continuous outage ineligible for fallback until numeric recovery.
  The option participates in production-evidence fingerprinting.
- Load-fallback evidence includes `fallback_status`, `fallback_reason`, a plain
  explanation, and remaining grace seconds in Current load forecast, the
  existing plan presentation, and exported diagnostics. Tests distinguish
  bridging, expired/disabled grace, missing/non-numeric inputs, invalid outage
  timing, ineligible continuous outages, and unready/incomplete models without
  weakening the model-quality gate.
- PV freshness uses the planning parser's final-interval coverage and the same
  timestamp validation used to admit tomorrow's forecast. Regression cases
  cover 23:30, the exclusive midnight endpoint, valid tomorrow coverage, absent
  or expired tomorrow data, naive timestamps, invalid values, and leading gaps.
  Existing continuous-horizon checks continue to reject incomplete plans.
  Freshness interval checks require a parsed timestamped value; regression
  tests reject old numeric arrays mixed with invalid dated records in both
  primary and secondary sources, while fresh ordered sources remain supported.
- Availability logging resolves known codes to bounded configured entity IDs,
  reports per-input recovery duration, and suppresses unchanged outages.
  Stable input identities group multiple reasons and discovery aliases,
  preserving the first-loss time through stale/unavailable/non-numeric
  transitions and partial issue resolution. Tests verify independent input
  recovery and genuine entity remapping.
  Arbitrary issue text and invalid entity values never enter logs. Evidence:
  `availability.py`, `coordinator.py`, `tests/test_availability.py`, and the
  coordinator transition/recovery tests.
- Conservative-bound calibration treats each local day as one dependent block:
  it computes a finite-sample 90% positive-residual score per day and applies a
  conservative 95% finite-sample upper quantile across those day scores. This
  prevents correlated 15-minute samples from overstating independent evidence
  while preserving the separate 90% leakage-free holdout coverage gate.
- Automatic control requires current coverage, production preflight and
  matching dry-run evidence. Upgrades from the retired safety bypass return
  to Review. Previously bypassed load models remain unusable until normal
  training qualifies a replacement, including when Recorder is unavailable.
  Runtime service errors and feedback confirmation remain observable. The
  `load_forecast_coverage_score` diagnostic sensor exposes the latest evaluated
  percentage (including a failed retraining score when the prior safe model is
  retained), its evaluation time, the active-model score,
  required threshold and model status.
  The complementary `current_load_forecast` diagnostic sensor exposes the
  expected load used for the current interval, its conservative upper bound,
  horizon coverage, correction state, model age, and source/fallback health.
  During refresh persistence, presentation retains one complete snapshot for
  the still-committed plan when half-hour replay coalescing replaces its bucket.
  Every lookup requires the published plan ID; no-plan, missing, invalid, stale
  model and unsafe-input evidence cannot borrow a different plan's forecast.
  Retention does not extend plan freshness or change command authority, and
  Home Assistant still marks entities unavailable on refresh failure. The
  48-hour/128-snapshot replay retention is unchanged. Core's publication
  notification also reflects cancellation of an obsolete AI explanation.
  Evidence: `tests/test_forecast_publication.py` exercises real Store upserts,
  immediate and coalesced persistence yields, interval-boundary and background
  execution listeners, Home Assistant result publication/failure handling,
  EV connected/disconnected contexts and obsolete-generation rejection.
- Readiness requires three training days with at least 80% valid buckets per
  day, 80% valid historical coverage, two
  leakage-free holdout origins with at least 144 aligned samples, MAE no more
  than 10% worse than previous-day persistence, and at least 90% conservative
  coverage. Bounded gaps from excluded EV charging, historical invalid power,
  or brief source outages no longer discard an otherwise usable day.
  Validation-only profiles may use the one or two earlier training days needed
  to score those first two origins, while production profiles still
  require three clean observations per clock bucket. Preceding days below the
  per-day coverage gate may provide aligned previous-day persistence samples
  but are never admitted to the production profile. Ready models are healthy
  through 24 hours, degraded
  through 72 hours, and stale afterward. Learning and initial quality-gate
  failures remain silent; missing mapping, unavailable Recorder after a model
  becomes unsafe, history exceeding the bounded query limit, and a model that
  remains unusable for 72 hours are actionable. Training occurs at startup,
  after source changes, and every six hours when due. A quality rejection
  allows an earlier retry on a new local day. Recorder errors retain the
  six-hour backoff. Recorder reads
  use adaptive UTC-aligned chunks with a per-entity state limit, beginning at
  seven days and narrowing to one day when necessary, and compact each chunk
  before continuing. Persisted training data includes profiles, validation
  metrics, source and contract identity, timestamps and the bounded cleaned
  load cache. Diagnostics exclude the cached interval values.
- A mapped load entity that has not yet been restored during Home Assistant
  startup leaves the persisted model and training cadence unchanged. The next
  coordinator refresh after the source appears can therefore train immediately
  while planning remains fail-closed during the transient absence.
- EV charging calibration retrains from the latest 30 days of Recorder history
  no more than daily. Failed or insufficient retraining retains the last ready
  model, while entity or configured charger-power changes force retraining.
- Config-entry version 2 migrates only the legacy measured-load mapping to
  `household_load_entity`; a legacy forecast-only mapping is removed and active
  control remains fail-closed until a real measured sensor is selected. The
  production evidence fingerprint includes the measured mapping and built-in
  forecast contract version, but excludes routine model values and retraining
  timestamps. A mismatch restores safe state and explicitly disarms production
  control. When startup finds the mismatch on a previously armed installation
  whose automatic-control intent is still active, it persists a restart-safe
  handoff and requires one fresh non-commanding safety validation plan plus final
  active-plan verification before re-arming; otherwise new dry-run review cycles
  remain required. Explicit operator arming also
  requires current preflight and matching evidence. Export Limit preflight
  verifies the live tariff's freshness and current interval against the
  published plan. Arm admission validates the tentative save before recording
  completion. If a replacement arm fails, Planner retries a failed rollback
  save during refresh and restores any suspended startup recovery. A ready
  installer retry waits for the Export Limit write gate to open. Relevant
  evidence is exposed through Current state, Next actions, calendar, diagnostics, and support
  surfaces without adding an entity. Tests cover normalization, cleaning,
  quality gates, correction,
  true interval aggregation, DST, age/source/corruption recovery, migration,
  Recorder failure and cardinality bounds, persistence, delayed notifications,
  conservative grid-limit use, action-time evidence, and deterministic
  operation with the built-in aggregate model.
- Runtime calibration snapshots retain dense near-term targets plus bounded,
  stratified targets through the complete planning horizon. Enabled lead-time
  models expose p10/p90-style bounded factors; conservative flexibility and
  battery calculations use lower PV and upper load while financial estimates
  retain the holdout-validated expected factor.
- Optional grid carbon-intensity series are normalized to gCO2/kWh. Carbon has
  a non-zero action score when the forecast varies, and EV allocation blends
  normalized effective cost with grid emissions according to configured
  priority order while accounting for conservative solar displacement.
- EV energy demand uses the live vehicle target and a persisted compact
  charge-rate calibration. Recorder history reads use Recorder's database
  executor when available and fall back to Home Assistant's generic executor
  only when Recorder is absent. The 30-day calibration import is split into
  adaptive chunks beginning at seven days; each entity query has an explicit
  50,000-state limit, dense chunks narrow to one hour, and the proven sub-day
  span is reused for later chunks. Only charging transitions plus the SOC values
  required around them cross back to the event loop, and a 20,000-row compacted
  history cap fails closed with a stable reason instead of allowing query or
  memory growth. Calibration accepts common charger and connector-status states
  plus SOC strings with percent units or comma decimals; only bounded session
  samples and aggregate model values are kept in `Store`.
  Learned rates are accepted only when the stored charging entity, SOC entity,
  and configured charger power match the current EV configuration; otherwise
  planning uses the conservative bootstrap rate while retraining.
  Configured charging feedback also accepts connector-status sensors;
  `SUSPENDED_EV` and `SUSPENDED_EVSE` are normalized as connected but not
  actively charging. Stopping still requires the charger switch to be confirmed
  off; suspended or disconnected feedback alone does not prove safe ownership
  release.
  Persisted Recorder calibration timestamps tolerate malformed or timezone-naive
  older values without raising through planner refresh. Docker smoke coverage
  validates the compact calibration lifecycle, and real-history replay fixtures
  validate charging-state and SOC formats outside the running HA smoke container.
- HVAC active planning is conservative: away mode off is preserved outside a
  persisted `precondition -> pre_peak_coast -> peak_coast -> release` tariff lifecycle. Every
  valid tariff slot in the configured 1-48 hour horizon is scanned, with the
  new 24-hour default. Relative pre-window baselines, both price
  deltas persisted at acquisition, contiguous peak boundaries, weather-led heat/cool selection, exact
  high/low comfort targets, least-cost thermally feasible runs, comfort coast,
  conservative maintenance load, and tariff-change fail-safe release are
  implemented. A missed preferred start can use the remaining contiguous
  lower-price slots before the peak; catch-up cannot cross a tariff gap or run
  beyond the applicable comfort target. Takeover snapshots configured switch/input-boolean zones,
  disables mapped automations, enables those zones, explicitly turns on the main climate
  entity, applies and confirms its target on the main thermostat first, and, when configured-zone
  synchronisation is enabled, then applies and confirms the same target on configured zone climate
  entities. Disabled synchronisation leaves zone climate targets unchanged while retaining
  switch/helper takeover. Target mutations require complete restorable main and synchronized-zone
  snapshots before takeover. The default-off option rejects configurations without a zone climate
  target, and failed acquisition restores the captured main mode and target before reporting
  rollback success. Options-aware discovery always validates the finite main
  rollback target and additionally validates configured-zone targets when
  synchronisation is enabled. Discovery validates the target fields chosen by
  rollback and rejects boolean setpoints, values outside the supported numeric
  range, and malformed selected ranges, including reversed finite bounds.
  Oversized setpoints remain reportable faults through discovery, state listeners,
  and context construction. `tests/test_control_runtime.py` verifies that such
  feedback still allows automation restoration and successful on-disk recovery.
  A late Dry transition after a head or damper write also withholds further takeover
  commands and retains the capability reason through restoration, manual overrides,
  failures while saving or retiring an unsent intent, and transient Dry during
  command readback. This includes generic zone switch and helper feedback. If
  Dry interrupts an accepted write, Planner checks its feedback before
  compensating. Dispatched zone and automation failures retain that check when
  Dry or a manual override arrives during recovery preparation. A malformed zone
  bound retains that zone's restoration baseline while other settings recover.
  Verified Off starts can continue through a matching Dry recall only when dispatch
  observed the head Off, subsequent feedback matches that recall, and concurrent
  capability checks pass.
  A same-interval refresh reports zone rollback faults when registry verification
  enables independent synchronization without a change in entity state.
  Off zones with entirely absent target attributes are
  deferred for that takeover, including provisional ownership persistence, retries,
  confirmation, and rollback; the planner never invents a rollback temperature.
  Main control, switch/helper takeover, and other zones remain eligible.
  `zone_targets_deferred` exposes this condition, and the next takeover reevaluates
  recovered zones. Unavailable or malformed-target zones retain safety checks.
  When a registered native Daikin head and zone on the same controller both
  report Dry and the zone exposes no targets, `climate_zone_targets_absent_in_dry_mode`
  blocks synchronized takeover, including verified independent-zone control with
  the general synchronization option off. It is reported at INFO, including brief blocks discovered
  by queued commands between refreshes. Concurrent faults still follow the
  normal warning and notification paths. An otherwise healthy HVAC-only startup
  waits and retries when Dry is the sole blocker without a persistent startup
  fault notification. The sanitized Dry-mode replay covers
  restoration of owned settings, Off recovery, and escalation when a target
  stays missing in Cool. Planner excludes blocked takeover load from grid
  projections and preserves independent EV confidence during load fallback
  when the concurrent faults are limited to HVAC. The executor
  and adapter recheck Dry after storing provisional ownership, during
  automation suppression, and at the first head or zone write. Tests cover real
  scheduler guard calls, a guard that fails as Dry starts, compensation after
  the last automation is confirmed off, and supported Off starts that recall
  Dry after activation. The audit distinguishes refusals after automation
  suppression from refusals before dispatch. Successful actions count material
  suppression only when the suppression call was dispatched. Planned and
  queued refusals use the same explanation and surface concurrent rollback-target
  faults first, including faults first observed during a late capability check.
  A queued coast refusal reaches preconditioning status through the execution
  audit without adding an outcome to preparation history.
  The Dry explanation remains visible after a compensated automation failure,
  which remains in the action audit.
  The live queue checks for Dry before cycle and action validation and records
  Dry refusals when an already-blocked continuation releases earlier ownership.
  The execution audit retains concurrent faults and dispatch evidence if
  automation suppression or restoration fails, including faults first observed
  after automation restoration.
  The adapter rechecks Dry after scheduler setup, at failed confirmation
  persistence, and during readback before the first actuator write. Planner
  saves only pending automation recovery before compensating a Dry-blocked
  takeover, including when that compensation is interrupted.
  For an unsent head command, confirmation and minimum-cycle intent are
  retired in the same write as the narrowed recovery ownership.
  An interrupted provisional ownership write in verified Dry retires the
  unmodified climate snapshots. Unused Off-start metadata from the aborted
  attempt cannot block automation recovery if AirBase becomes unavailable.
  Queued Dry refusals stay visible while prior preconditioning is still
  owned, and concurrent availability warnings name only faulted zones.
  A local dispatch refusal creates no automation restoration ownership, and
  a failed synchronized suppression retains only automation recovery before
  compensation. A Dry transition during that compensation reaches the audit.
  Cancelling acquisition in verified Dry before actuator dispatch retains only
  prior ownership and attempted automation suppression. If an accepted suppression
  is still awaiting feedback, Planner waits for Off after saving recovery so the
  release retry can restore On. If readback times out or recovery is interrupted,
  the saved suppression evidence makes release explicitly re-enable the automation
  despite cached On, including while zone target restoration remains deferred.
  A queued takeover after Dry ends resolves pending suppression before writing
  to the HVAC, including when no thermostat baseline remains in ownership.
  Post-dispatch compensation also rechecks Dry and concurrent
  faults after restoring the automations. A manual override before any HVAC
  dispatch uses the same automation-only recovery, including when Off feedback
  times out or Dry begins during compensation. Emergency shutdown
  remains available for an Off baseline when dispatch is uncertain or Dry is
  unverified. Queued refusals also retain Dry and other capability evidence
  when a concurrent manual override supersedes saved climate settings. Planner
  rechecks Dry after saving and reconciling the supersession, including a failed
  save before the first actuator write. It rechecks after the failed guard's
  supersession save and after final readback while the HVAC is still untouched.
  Rollback settles accepted automation and generic zone writes before compensating
  for a head or sibling override. If Dry first appears while a supersession is
  saved, a dispatched thermostat write settles under its original confirmation
  deadline before compensation.
  A scheduler guard failure before the first synchronized actuator dispatch
  retires untouched snapshots and retains only outstanding automation recovery.
  Synchronized takeover, including actions that explicitly request zone
  synchronization, revalidates availability and live rollback targets
  after the provisional ownership save and through the first actuator's
  dispatch checks, including active zones with a previously saved baseline and
  zones excluded while Off that report Heat or Cool before dispatch.
  The audit records both Dry transitions observed by live checks. An episode
  observed only by execution invalidates plan reuse after Dry ends. If recovery
  observes the exit, INFO records it immediately and the audit retains the
  earlier Dry refusal alongside any genuine target fault observed after the
  exit. Current state keeps both zone classifications visible
  even when a malformed target exceeds Recorder's numeric range.
  A planning refresh during verified Off-start recall cannot produce a false
  Dry exit while the head is still in Dry. A release queued solely from that
  provisional Dry evidence is rechecked after the start confirms Heat or Cool,
  including when confirmation finishes during the refresh. A recovery fault
  saved before or after planning still triggers release.
  Dry that starts while retiring an unsent confirmation blocks climate rollback
  even if retirement fails. A superseded or already confirmed command is
  excluded when preserving earlier readback uncertainty, including a head target
  confirmed before the first zone write was prepared.
  Recovery and ownership completion clear superseded climate baselines and
  confirmations for overrides that arrive during either save, including when
  cancellation interrupts ownership or accounting persistence after the adapter
  returns. An interrupted provisional save also honors user changes with healthy
  live capability. Errors retiring an unsent intent, releasing prior ownership,
  or saving recovery preserve the original cancellation and attach the recovery
  failure as its cause. A failed replacement before actuator dispatch restores suspended
  automations and retains an earlier pending confirmation with its original
  context, subject to manual supersession.
  Audit marks a command as issued only after local service preflight, preserving
  feedback evidence from earlier dispatches when a new target is rejected.
  A locally rejected first actuator in a
  synchronized takeover retires its untouched snapshots, even if the Dry
  feedback arrives after the local rejection. Per-zone outage identity warns
  on a new missing Cool target even when another zone was already faulted.
  The notification checks live rollback-target faults before notifying, and both
  state and action sensors list unavailable zones separately from Dry zones.
  Discovery retains legacy head target validation when synchronization is disabled.
  Changes to the verified zone set invalidate the plan fingerprint in Dry even
  when the climate states and attributes are unchanged.
  Tests in `tests/test_discovery.py` and `tests/test_hvac_adapter.py` cover recovery,
  frozen exclusions, failed-command rollback, and target recovery during main-unit or zone-switch activation. Fresh-context recovery is accepted only for deferred configured zones during the explicit main turn-on phase or an unambiguous zone-switch call, with no user/parent attribution and compatible restored targets. Main-unit turn-on may restore the remembered mode before the requested mode is applied; zone-switch feedback must match the command-time head mode, or the requested mode when the head is off. Deferred zones may then follow the explicit main-unit mode command during its service/confirmation window, with no user or unrelated parent attribution, no auxiliary-setting changes, and only compatible recovered targets within the bounded command settling period. Regression coverage reproduces off/null-target to heat/restored-target feedback without aborting the adapter transaction, including a cooling request that first restores remembered heating; attributed changes, unrelated zones, inactive modes, active-zone target changes, auxiliary settings, invalid targets, and feedback outside startup retain manual-override handling. It publishes affected entity IDs in Current state
  and Next actions, hard-suppresses new HVAC takeover candidates while keeping
  releases eligible, and creates one recovery-aware notification.
  Execution repeats the check immediately before adapter construction so the
  race path cannot acquire ownership, start the scheduler guard, mutate a
  device, or create a failure pause; adapter checks remain the final boundary.
  For an originally-off main thermostat, the active mode revealed by turn-on is
  persisted before planner mode selection, restored before returning to off, and retained as
  unresolved ownership if it cannot be recovered. Earlier mode or target restoration failures do
  not skip the independently attempted and confirmed off cleanup. Unresolved main state is
  persisted for release and safe-state retries and blocks new acquisition until recovered, but a
  manual main-thermostat change durably supersedes that snapshot
  before release actuators run and is preserved across restart recovery. Pending
  transaction feedback suppresses only matching scalar/range targets or expected
  intermediate mode transitions; off-to-active feedback is expected only during
  the adapter's explicit turn-on phase. A different manual target or unexpected
  mode bypasses the scheduler guard, synchronously aborts acquisition rollback,
  release, or safe-state main restoration, preserves the user's main state, and
  restores subordinate ownership. Pending zone feedback is matched to the exact
  action or rollback target. A configured switch/helper's coupled climate entity
  may publish only the corresponding off-to-active or active-to-off transition
  with the actuator call's Home Assistant context while that call and
  confirmation are explicitly phased. A context-free sibling refresh requires
  an unambiguous actuator/climate entity-ID pair, except for the bounded deferred-zone main-startup recovery described above; unrelated zone, user-context,
  target, and auxiliary-control changes still supersede the transaction. A different user
  target synchronously supersedes and durably removes only that zone's baseline
  before the remaining rollback actuators run. Await-to-actuator boundaries recheck supersession after main
  snapshot persistence, mode confirmation, and automation disable. It preserves
  the original snapshot across peak transitions. Release
  restores zones, re-enables only automations that were active before takeover,
  retains unresolved ownership for
  retry. Ordinary lifecycle release restores the original main mode, target and power
  state; unresolved acquisition recovery retains its persisted main snapshot
  unless a manual main change supersedes it. An ownership-free
  release is a no-op, and only actual `set_hvac` attempts consume the daily
  climate command allowance. Comfort-boundary
  release of planner-owned control is held through the recorded peak end to
  prevent reacquisition. An unowned comfort-boundary state still scans future
  tariff evidence so a pre-peak takeover is not lost while existing automations
  remain responsible. Planned action attributes use explicit Home Assistant-local
  dates and times. A compact
  HVAC thermal model records current indoor temperature, optional Daikin power,
  and optional weather temperature samples. Version 2 requires samples at least
  five minutes apart, ignores sensor deltas below effective precision, excludes
  HVAC start/stop/mode transitions, requires explicit stable heat/cool mode and
  power evidence for active learning plus explicit off/idle evidence for passive
  learning, rejects implausible rates instead of
  clamping them, and derives medians from bounded rolling windows. Legacy
  unbounded statistics are reset before a new anchor is accepted. It also
  tolerates timezone-naive timestamps and comma-decimal strings and ignores
  non-finite values. Refreshes inside the five-minute minimum preserve the last
  eligible anchor; stable observations therefore mature during refresh storms.
  Mode/power transitions and invalid or over-two-hour gaps advance or reset the
  anchor without changing the version-2 schema or persisted statistics. Planner
  tests cover replayed cold/heating and
  warm/cooling thermal samples feeding preconditioning projections. Docker
  smoke coverage validates one active HVAC power sample from Home Assistant
  climate/power entities plus occupied preconditioning, expensive-period
  automation suppression, and restoration through Home Assistant services.
  Planner, adapter, coordinator, executor, configuration, discovery, service,
  replay, and diagnostic tests cover full-horizon detection, cold/hot target
  selection, catch-up starts, zone takeover/rollback, helper overrides, owned comfort handoff, peak
  continuation, production/pause-blocked safety release, persisted tariff
  thresholds, and release evidence.
  Installations with an external schedule-versus-manual classifier can map its
  scheduler-change boolean and timer as a required pair. The adapter starts and
  confirms both before takeover, zone/climate commands, compensation, or
  release; incomplete, unavailable, or unconfirmed guard helpers fail closed so
  planner commands cannot engage the authoritative manual-override path.
- Enphase execution, verification, hold, minimum-savings gates, and profile
  action generation are implemented. The planner can set a configured
  arbitrage profile when deterministic forecast solar-export value exceeds the
  threshold and restore the configured AI profile when takeover is no longer
  justified.
- HVAC automation/zone takeover and Enphase profile commands use bounded,
  transactional compensation. Any automation, zone, or saved profile that
  cannot be restored remains in ownership for a later refresh or
  restore-safe-state retry.
- Only an explicit allowlist of decision inputs can request replanning. AI
  result, integration-owned control, climate automation, and high-frequency
  observed power entities cannot create feedback loops; observation-only
  values are sampled on planning boundaries. Material changes are debounced,
  constrained by a one-minute non-manual refresh floor, and coalesced. A stable
  decision-input fingerprint skips planning, execution, snapshots, and
  persistence when no material input changed, while explicit manual replans
  always force a fresh computation.
- Coordinator startup schedules recurring wall-clock planning-interval boundary
  refreshes on the same epoch cadence used by decision fingerprints, without
  also registering a fixed `DataUpdateCoordinator` poll, in addition to material-
  change replans. Non-hour-divisor intervals therefore neither drift nor share a
  stale fingerprint bucket. Planner cost previews use the configured planning
  interval rather than assuming a fixed slot duration.
- A previously requested-active and armed installation preserves production
  arming, device ownership, and EV reservation on startup. Home Assistant's
  `async_at_started` boundary immediately runs an awaited refresh and preflight.
  A healthy result remains armed silently. An unsafe result disarms before
  best-effort restoration and preserves automatic intent in `waiting_for_safe`.
  Changes to dependencies wake recovery, with a 30-second fallback retry.
  Only notifications wait 30 minutes. Reactivation
  requires one fresh safe committed plan before safe-state
  reconciliation, evidence refresh, re-arm, active refresh, and final readiness
  verification. Whole-system shutdown preserves control state; runtime unload,
  operator disable, explicit safety-gate arm or disarm, pause, and configuration
  changes retain precedence. A temporary all-control pause encountered during
  setup or reload disarms and restores safe state but persists a restart-resumable
  recovery handoff, so recovery waits for the pause to clear before re-arming.
  Terminal operator cancellation dismisses the
  superseded recovery warning. A failed configuration-reload platform unload
  resumes the disarmed recovery lifecycle on the still-loaded coordinator. A
  restarted disarmed recovery resumes with its counter reset.
  Configuration callbacks serialize preparation and reload per coordinator,
  then recheck the replacement runtime and latest topology. Separate data and
  options writes from one settings save cannot queue a second unload that
  cancels recovery. A genuine mapping change arriving during reload is still
  applied with a fresh handoff. Real Home Assistant entry/platform regression
  coverage in `tests/test_upgrade_runtime.py` verifies that recovery survives
  separate data/options notifications; `tests/test_lifecycle.py` also covers
  concurrent callbacks, later topology changes, and callbacks after unload.
  A production-evidence mismatch found while reconciling a previously armed
  startup follows the same disarmed recovery lifecycle, so migrations cannot
  leave automatic-control intent stranded without a background recovery task.
  Recovery is registered as Home Assistant background work so its grace and
  validation waits cannot hold bootstrap open.
- EV ready-by wall times are resolved in Home Assistant's configured timezone,
  normalized to UTC, and handle next-day rollover, DST folds, and nonexistent
  local times. HVAC suppression and precondition projection windows compare
  timestamps, so their duration is independent of planning interval.
- Planner contexts retain per-source forecast confidence. The plan-wide
  production score is capped by required tariff, PV, and household-load
  sources, while tariff, solar, load, climate, EV, and Enphase action gates use
  only their relevant source and device evidence. A low optional carbon source
  therefore cannot suppress climate control. Low weather confidence blocks new
  climate acquisition at its configured threshold. A confirmed owned lifecycle
  may continue through a bounded advisory-weather grace without inflating weather
  or climate confidence; it must retain fresh non-weather safety evidence. Degraded input
  issues, capability failures, and scoped pauses are isolated to their control
  area, including startup reconciliation and command-authority reporting;
  occupancy availability is scoped to climate. Unsafe or unrecognized shared
  planning health remains a global fail-closed boundary.
  Heating below the comfort range and cooling above it are directionally safe
  takeover operations when their targets remain within configured bounds. When an opted-in
  away preconditioning period begins later, the plan includes both an immediate
  away-off command and a future lifecycle when the latter remains feasible
  after the resulting minimum rest period. If the lifecycle is already due, it
  can start directly without first creating an away-off rest period. Existing away-off ownership is
  retained when no candidate qualifies. Away HVAC-on execution additionally
  requires complete timestamped, numeric, reason-coded lifecycle evidence, and
  minimum-cycle continuation is limited to the same persisted mode and period
  timestamps. Malformed legacy away-off start evidence uses a valid takeover
  timestamp as its conservative fallback. An active lifecycle releases
  ownership when its relevant confidence falls below threshold.
- HVAC mode timing persists separately from actuator ownership in `hvac_cycle`.
  Confirmed planner stops retain their feedback boundary through completed release,
  rollback, persistence and reload; new lifecycle acquisition cannot bypass the
  configured rest interval. Both fallback and economic candidates are withheld
  as a complete schedule until a mode-changing start is eligible. Execution reads
  current timing and mode again, including immediately before command dispatch.
  No-op commands, targets and zone continuations do not extend dwell. Safe stops,
  original-baseline restoration, sensor-loss recovery and manual handoff remain
  immediate. An unresolved mode intent continues to block automatic starts
  after its 180-second readback deadline. Only feedback matching that command's
  requested mode can reconcile it. Fresh but contradictory baseline feedback
  does not prove that a delayed command cannot still act. Restoration issues and
  confirms an explicit compensating mode command when uncertainty survives,
  including when the original baseline is already displayed. Compensation
  reserves a full conservative rest when its mode-change time is unproven;
  ordinary target/zone/no-op refreshes do not. Persisted confirmation of the
  exact head command retires an obsolete legacy readback lease without another
  compensation or timer reset, including after reload. Other entity/context
  records and newer unresolved intents retain their recovery requirements.
  Passive feedback cannot confirm
  an unsent compensation. Legacy pending mode-command records also require
  compensation even when no independent cycle record exists yet. Known unsent intents are retired,
  preserving any older unresolved intent they temporarily superseded. Blocked
  fallback candidates release their speculative HVAC load before EV scheduling,
  so readiness, capacity and cost use the retained baseline. Older stores start with no new timing
  evidence and retain their existing ownership-based guard. Evidence:
  `hvac_cycle.py`, `hvac_adapter.py`, `executor.py`, `planner.py`, `coordinator.py`,
  `storage.py`, and `tests/test_hvac_cycle.py`, alongside the original constraint,
  airflow, restoration and manual-override regressions.
- Every integration-owned sensor and binary-sensor attribute payload passes
  through a shared UTF-8 byte budget below Recorder's hard state-attribute
  limit. Oversized nested evidence is compacted deterministically while
  retaining the entity's top-level attribute contract and publishing an
  `attributes_truncated` marker. Calendar summaries, descriptions, locations,
  and UIDs have explicit byte bounds; adversarial Unicode and nested-payload
  tests cover each dynamic entity metadata path.
- Decision Summary thermal diagnostics share one freshness pass per source
  and mode within each attribute read. The work-count and expiry regression in
  `tests/test_sensor.py` exercises the published attributes with full retained
  windows. See `docs/entity-publication.md` for measurements.
- Dry-run actions are recorded as intentionally skipped with the stable
  `dry_run` reason. Plan-wide violations remain on plan health instead of being
  copied to unrelated action rejections, including neutral Enphase restores,
  and materially identical audit/comparison records are coalesced with first/
  last occurrence evidence. AI explanation is refused for unsafe or
  zero-confidence plans and reused only while a bounded action, forecast
  preview, issue, and cost signature remains unchanged. Provider work runs as a
  cancellable single-flight task only after a button press, so provider latency
  cannot hold the coordinator refresh lock. Plan commits never initiate or
  retry provider work; they only cancel an in-flight result when its evidence
  becomes obsolete. Final publication is serialized with plan commits, and
  sensors expose the result only when its material fingerprint matches the
  current safe plan. Accepted advice remains visible across regenerated plan IDs
  with an equivalent material signature. Changed plans show bounded pending
  metadata while provider work is in flight or rate-limited, and a single
  delayed retry runs when the provider-call window opens.
- Forecast snapshots and dry-run comparisons use 30-minute UTC buckets,
  time-based retention, and defensive hard caps. A forecast snapshot still
  carries twelve five-minute near-term targets, so the calibration learner
  retains dense target coverage while scanning and serializing at most 128
  snapshots instead of every refresh in a two-day window. Each bucket keeps a
  bounded list of superseded plan IDs and AI provenance so delayed explanation
  metadata remains attachable, plus up to twelve materially distinct action
  variants for operational replay, prioritizing negative-price and active EV
  allocations at the cap, and one successful Recorder-import summary without
  retaining duplicate forecast and training payloads.
- Store persistence serializes concurrent writers and tracks mutation/saved
  generations. Transient failures remain dirty and retryable, including writes
  arriving during an in-flight or delayed save. Home Assistant Store JSON
  serialization runs in its executor, using a captured copy-on-write root so
  large retained histories do not block the event loop.
- Forecast calibration explicitly drops legacy models and rebuilds current
  model fields from bounded timestamped evidence when persisted raw or unique
  counters are inconsistent or implausibly large. Bounded processed-observation
  observation-plus-lead identities prevent duplicate training without dropping
  older observations or newly available lead buckets that arrive out of order.
- Preflight discovery blocks only configured and enabled EV, Climate, and
  Enphase control areas. AI
  provider configuration remains advisory, custom Enphase control services are
  discovered consistently with execution, and keep-on requires an available
  persistent switch/input-boolean. Partial
  EV, Climate, or Enphase installations can arm independently;
  dry-run-only installations keep discovery advisory and cannot claim active
  production readiness without an enabled controllable area. AI availability
  requires both the configured `ai_task` entity and registered
  `ai_task.generate_data`. A newly registered AI Task's initial `unknown` state
  is requestable, while a missing entity or explicit `unavailable` state remains
  blocked; sensor and preflight evidence expose configured, effective
  availability, and a stable reason while Explain remains advisory.
- Preflight distinguishes historical dry-run evidence from current activation
  safety. `safe_to_activate_now` additionally requires a current healthy,
  non-zero-confidence plan, a recent successful coordinator refresh, at least
  eight usable priced hours (or the full configured horizon when shorter), and
  no active control pause. Historical evidence is invalidated when the required
  control areas, mapped entities/services, or decision/control policies change,
  while runtime planner/dry-run mode, per-run EV ready-by changes, and advisory
  AI settings are excluded so an intentional dry-run-to-active transition
  retains valid evidence. The executor and readiness sensor independently fail
  closed on a mismatch, missing state, non-boolean armed value, or malformed or
  unreasonable evidence counter. Pause
  parsing is shared and timezone-aware; malformed active and legacy pause states
  remain paused rather than failing open. Expired records report inactive and
  expired at the report timestamp while retaining reason, assets, and expiry.
  `active_control_ready` still requires the independent production arm.
- Planner refreshes are serialized behind a coordinator lock, and stale planner
  results are discarded before they can overwrite the active plan, including
  when a mapped input changes during the durable save. Current
  plans are committed while persistence is delayed, then device execution runs
  through a separate command lock after the refresh and Store scopes exit.
  Slow service-feedback confirmation therefore cannot block input collection or
  planning; queued plans coalesce to the newest generation, and execution checks
  staleness again between coordinated device actions. While an options update is
  waiting for command authority, queued execution compares its planned options
  with the live configuration even if the refresh generation still matches.
  This includes a change back to previously handled entry options while the plan
  was queued or its first command intent was being saved.
  After the command-lock wait and between actions, it also checks the captured
  tariffs and merged entity mappings. A change requests one coalesced refresh
  before another command uses those inputs. An owned EV safety stop can finish
  while the plan changes. Independent HVAC commands then require current plan
  authority. An ordinary scheduled EV stop also rechecks plan authority and
  its execution window after storage and feedback preparation.
  Each execution attempt
  notifies Store-backed entities, unexpected per-plan failures do not strand a
  newer queued safety plan, and unload clears queued work before awaiting the
  current device transaction's confirmation, rollback, and ownership-persistence
  boundary. Teardown also drains any refresh already inside the planner lock;
  queued refreshes become no-ops, and ownership cleanup re-reads state after
  helper-service waits so concurrent device ownership cannot be erased.
  Settings callbacks queued during unload recheck which runtime is still attached.
  Permanent removal repeats the drain if a failed unload had resumed listeners,
  drains admitted settings updates without waiting on Core's reload lock, and
  checks persisted ownership after the final flush. The training lock is retired
  at removal and released when any outstanding Recorder job drains.
- Non-response integration services queue coordinator work in the Home
  Assistant task loop so service calls return quickly; only the explicit
  `export_diagnostics` response service awaits and returns a payload. Service
  reason inputs are bounded and restricted to compact audit codes.
- The `set_ev_ready_by` service validates local time input, normalizes accepted
  values to `HH:MM`, persists the central EV setting, and queues planner work.
  Ready by, opportunistic charging, and its import-price threshold are exposed
  only in EV settings; setup removes their obsolete duplicate entities without
  changing the stored option values.
- Climate, EV, and Enphase each expose a translated device control switch on the
  same Energy Planner device. Automatic control remains the guarded master arm;
  disabling a device restores only that asset, failed restoration leaves the
  selector unchanged, and enabling an area while armed passes preflight without
  disarming unaffected controls.
- All integration services accept an optional `config_entry_id`. A single
  loaded runtime remains backward compatible, while multiple runtimes reject
  ambiguous calls and route explicitly targeted calls to the selected entry.
- EV, Enphase, and Daikin adapters avoid duplicate commands where current
  observable state already matches the requested state. Native EV no-op
  decisions are skipped without consuming command caps.
- EV, Enphase, and Daikin adapters fail closed on Home Assistant service-layer
  errors and return auditable command results instead of raising through the
  planner task.
- Device execution is rate-limited per asset/action kind through a configurable
  command cooldown, while failsafe restore remains exempt so recovery is not
  blocked.
- Config-entry unload and setup-failure paths restore planner ownership without
  scheduling fresh planner work during teardown or failed setup. Listener/timer
  shutdown and an explicit teardown marker also suppress already-queued plan
  commits until a failed unload resumes the coordinator. A failed
  unload restore refuses the unload, disarms production control, and keeps the
  coordinator operational for retry and diagnostics without a fresh replan.
- `export_diagnostics` returns the same redacted compact config-entry
  diagnostics payload exposed through Home Assistant diagnostics, with tests for
  token, coordinate, address, raw prompt, raw model response, location-history
  field redaction, entity mapping, plan metadata, and
  bounded recent outcomes.
- Diagnostics and system health expose rolling refresh metrics when supplied by
  the coordinator, including refreshes per hour, last trigger,
  skipped/coalesced counts, phase durations, and the usable optimization
  horizon, while remaining compatible with older coordinators.
- Multi-entry system health is deterministic, reports aggregate worst-case
  health, and includes bounded per-entry summaries. Ownership diagnostics also
  reflect reservation-only and provisional EV recovery state.
- Home Assistant validation is covered by Docker smoke coverage, Home Assistant
  `check_config`, unit tests, replay fixtures, live-schema fixtures, and
  real-history replay fixtures. The optional
  `scripts/export-real-validation-bundle.sh` command remains available for
  later validation against an operator's actual Home Assistant instance, but
  real-instance execution is not required for the current covered status.


## Stable release preparation (September 2026)

- Recovery persistence observes the actual Home Assistant Store write hook. Write
  and serialization failures remain dirty and block new acquisitions; cancellation
  drains the write and shutdown flushes deferred data before acknowledging it.
  Evidence: `durable_storage.py`, `tests/test_storage_runtime.py`.
- Real HA upgrade/reload/restart tests use a synthetic 0.9.18 Store/config fixture,
  preserve the live Mode entity ID, manual override and unresolved ownership and
  reservation. Missing legacy vehicle targets create a fixable Repairs issue. Repairs and Reconfigure share target validation and preserve legacy mappings. Repairs retries migration immediately through the public Home Assistant API. Repair and Reconfigure reject changes during migration and configurations from newer integration versions. Real failed-setup, repair, and restart evidence is in `tests/test_repairs.py`.
  Evidence: `tests/test_upgrade_runtime.py`, `tests/fixtures/upgrade/0.9.18.json`.
- Entry deletion removes resolved per-entry storage and retains unresolved evidence.
- Vehicle target migration repairs use Home Assistant's issue registry ownership
  and refresh APIs. At startup `migration_recovery.py` reconciles only existing
  `legacy_vehicle_target_` issue IDs, including saved ownerless records. It
  adopts pending repairs in place and preserves their creation time and ignored
  status, including repairs with a saved target and a failed migration retry.
  Native refresh removes notices for removed or migrated entries and cancels
  that cleanup if an update raises. Removal also clears any ownerless record for
  the entry. `tests/test_repairs.py` covers startup, restart, disabled-entry
  visibility, removal isolation, and interrupted refresh with the real registry.
- The 1.4.0 minimum and pinned baseline were HA 2026.10.0. Migration recovery uses the
  public retry API directly; obsolete restart branches, strings and tests are
  removed. Schemas import Probatio directly; binary-sensor device classes use
  the current constant module. Tests still initialize HA before collection to
  match host startup order and preserve clean combined-runtime shutdown.
  Charger callers use `EVChargerAdapter` directly. Unused private state,
  schema and planning helpers are removed; relevant EV simulation and settings
  assertions exercise the active implementation.
- Entity attribute compaction iterates only retained nested mapping entries,
  avoiding full mapping copies while preserving ordering and UTF-8 byte budgets
  (`entity.py`, `tests/test_entity.py`).
- Support policy and tooling versions come from HACS/pyproject through
  `scripts/support_policy.py`. Weekly compatibility jobs pull their runtime image.
- Deterministic component ZIP/checksum creation runs before publication; runtime
  smoke installs the unpacked artifact. Exact image/tool metadata is retained.
- Current configuration, public contracts, upgrade/rollback and data-retention
  policy are in `docs/stable-release.md`; the old specification is archived.
- `docs/release-checklist.md` retains real operating evidence as a manual stable
  release acceptance check. Synthetic validation does not claim household acceptance.
  Release asset packaging checks the release tag against the manifest version and
  verifies packaged runtime behavior without requiring an observation attachment. The Release Assets
  workflow supports manual repair using an existing tag and attaches assets to
  that same release without moving the tag.
  `tests/scripts/test_release_tools.py` verifies that every scenario rejects
  missing, blank, and non-string evidence references.

### Expired climate comfort holds

- `planner_hvac.py` resolves a persisted hold-only `released_until` before
  ownership-dependent comfort and override checks. A future hold prevents
  reacquisition, and an expired hold permits normal preconditioning immediately,
  including at or beyond either comfort boundary. Additional ownership and failed
  restoration metadata retain the existing recovery path.
- `tests/test_planner.py::test_hold_only_state_expires_before_comfort_handoff`
  covers serialized timestamps before, at, and after expiry on both boundaries.
  `test_expired_hold_keeps_unresolved_hvac_ownership_recovery` verifies that
  unresolved actuator ownership is still restored before any new takeover.


### Shared charger vehicle profiles

- Planner settings expose charger power and charging policies. Dedicated and shared vehicle editors own SOC, target SOC, ready-by, vehicle power and initial calibration. Vehicle power is an optional override capped at the mapped charger's rating. Omitted overrides follow the charger rating. Initial calibration is in a collapsed Advanced section and uses the existing persisted keys. The settings schema excludes profile-owned fields, preserving hidden legacy values even after the last profile is removed (`tests/test_vehicles.py`, `tests/test_config_flow.py`).

- `vehicles.py`, `config_flow.py`, and `entry_data.py` provide repeatable vehicle profiles without flattening car telemetry into charger settings. `select.py` and `sensor.py` expose selection, resolved identity, and detection reasons. Required target SOC comes from a sensor only; ready-by and charging characteristics are per vehicle.
- `coordinator.py` resolves home/port/charger evidence, listens to all vehicle entities, persists Manual selection across reloads and resets it on unplug. EV charging overrides are removed synchronously at a session boundary before the replacement vehicle’s planning context is built. The exclusion of a previously connected vehicle survives restart until the port disconnects or independent charging evidence confirms its identity. See [vehicle reconnection](ev-scheduling.md#vehicle-reconnection). Listener saves also persist port-only evidence changes, and queued unplug boundaries following unknown feedback reset the session. Queued saves read the current session to preserve newer selections. Ambiguous or unavailable evidence withholds EV commands while permitting unrelated household planning.
- `vehicles.py` checks source timestamps for optional per-car power, unique home and port evidence, and active charger feedback. `inputs.py` passes detection reasons to `planner.py` so an unresolved identity has its own rejection. `tests/test_vehicles.py` and `tests/test_planner.py` cover recovery, conflicting evidence, unchanged watts, queued and delayed conflicts, port outages, restart and expiry, session guards and rejection text.
- `executor.py` releases old session ownership without commanding the charger. `ev_adapter.py` checks the captured vehicle/session token at each service boundary, including retries, helper writes and restoration. A previous vehicle's pending command cannot cross a detected session boundary.
- `VehicleCalibration` learns separately from completed, continuously attributed local charging intervals. `training.py` excludes shared-charger Recorder history from vehicle calibration. Queued charging stop/resume and unavailable events discard pending learning even without an intervening refresh. Incomplete learning is discarded on restart or interrupted identity; completed per-car models persist.
- Runtime profile deadlines are excluded from topology and production-evidence fingerprints; updates invalidate pending plans and replan without disarming household control. Charger-first setup accepts shared feedback without legacy vehicle mappings. Unmanaged charging retains conservative load projections, and confirmed unplug events release stale reservations even across rapid replug. Monotonic unplug generations ensure an older pending ownership write cannot consume a newer unplug boundary, including same-car reconnection. Percent-suffixed SOC uses the same normalization in session validation and calibration.
- `tests/test_vehicles.py` exercises these regression paths plus BMW-style connection/location states, away charging, unknown/ambiguous identity, target loss, guest mode, unplug reset, reload, physical swaps, stale command tokens, storage isolation, profile configuration and UI entities. Full validation remains `scripts/docker-validate.sh`.
## Economic climate planning

The automatic climate policy collects ownership-tagged observations, validates a
learned normal-operation baseline chronologically, and compares preconditioning
with normal operation using the same EV allocation and site-energy model.
Readiness never arms production control. Manual intervention, uncertain inputs,
unsupported battery dispatch and failed restoration remain blocking conditions.

Implementation evidence: `climate_inputs.py`, `climate_learning.py`,
`climate_economics.py`, `climate_optimizer.py`, `climate_runtime.py` and the existing
planner/executor transaction paths. Regression evidence is in
`tests/test_climate_engine.py`; the complete Docker gate remains mandatory.
See [Climate decision policy](climate-decisions.md) for settings, model limitations
and the distinction between observed energy and estimated avoided cost.

Climate review regressions additionally cover policy-switch restoration,
arrival deadlines inside forecast slots, conservative terminal battery state,
EV/grid capacity, per-room chronological validation, observation contamination,
actual validation-window expiry and requalification, and interval-aligned energy
comparisons. A bounded candidate set receives complete validation, with explicit failure when
mandatory start/target coverage exceeds its budget; solar interpolation never extrapolates beyond forecast coverage.

Further climate review coverage exercises exact persisted phase boundaries within
new slots, candidate-order independence, paired demand uncertainty under negative
tariffs, per-room arrival/recovery, zone activation prediction, observation-only
legacy restoration, arrival beyond release, learned normal target selection and
successful candidate selection on a covered 12-hour forecast. Normal-operation
lookup uses the same 0.25°C grid in validation and runtime simulation.
Runtime simulation indexes normal history by local weekday class and hour, then
applies the same chronological, weather and neighbour rules in source order.
AI projection shares those lookups across expected and conservative trajectories.
Climate and AI projection tests compare complete trajectories and projected load.

### EV scheduling extension

- Idle-start comparisons in `ev_optimization.py` evaluate a later schedule
  alongside the immediate candidate within the existing search budget. The
  Saturday forecast replay in `tests/test_ev_daylight_cost.py` covers deferral,
  insufficient later charging capacity, and a clear early solar saving.
  `tests/test_ev_optimization.py` verifies partial and zero export caps, paired
  forecast and battery estimates, partial-slot costs, minimum dwell and equal
  readiness. `tests/test_control_runtime.py` covers export changes before
  dispatch. Decision summary and the EV calendar expose the comparison.
  `tests/test_executor.py` and `tests/test_sensor.py` cover dispatch evidence
  across confirmation retries, interrupted processing and replans.

- `ev_optimization.py` evaluates physical charging, partial slots, capacity, soft readiness margins, battery opportunity cost, and bounded search; `tests/test_ev_optimization.py` includes an exhaustive small oracle and a 48-hour runtime bound.
- `ev_policy.py`, `ev_telemetry.py`, and `ev_runtime.py` define optional number capabilities, measured performance, conservative session spending, and command leases. `tests/test_ev_runtime.py` verifies ordering and failure paths; synthetic schema/history fixtures exercise the same parsers.
- Existing multi-EV reservations remain authoritative; this change does not implement joint multi-EV scheduling. See `docs/ev-scheduling.md` for policy defaults and modelled-cost limitations.

- `ev_capacity_readiness_buffer.json` replays capacity exclusion and buffer preservation through generated plans and real Home Assistant services. Calendar regressions distinguish physical limits, partial-slot energy, and actual completion times.
- The full Docker gate includes optional number controls, feedback, persisted recovery metadata reload, packaged-install smoke validation, prior-release upgrade recovery, and unchanged cross-entry reservation tests. The 576-slot benchmarks include fixed and variable power with chronological battery economics and enforce the five-second limit.

- Candidate-constraint regressions cover active Continuous sessions with retained future windows and low-price charge-now triggers in Split/Adaptive modes. Calibration regressions include measured stalls and immature-model diagnostics (`tests/test_ev_optimization.py`).

- Runtime recovery regressions verify that lease expiry stops a previously-on baseline and that a confirmed stop ends spending despite failed number restoration (`tests/test_control_runtime.py`). A retained-night-window regression prevents daylight preference displacing cheaper charging (`tests/test_ev_optimization.py`).
- Peak-price daylight regressions (`tests/test_ev_daylight_cost.py`) reproduce an evening 40 c/kWh window with feasible 9.3 c/kWh morning capacity, across Continuous, Split and Adaptive, including a previously retained expensive schedule. Additional evidence covers partial daylight seeds, solar export opportunity cost, legacy missing/zero effective prices and diagnostics after capacity revalidation. All three strategies retain daylight eligibility before earliest-start when cheap overnight seeds lack physical capacity or miss the readiness buffer. Equal-cost daylight ties and necessary expensive readiness slots are covered by `tests/test_ev_optimization.py`; `scripts/docker-validate.sh` remains the complete gate.
- Combined daylight/ready-by presentation regressions use learned rates and limited overnight capacity to demonstrate final modelled cost above both seed estimates. Both the action explanation and daylight status avoid claiming cost neutrality (`tests/test_ev_daylight_cost.py`).

- `test_confirmed_stop_is_not_billed_again_on_the_next_telemetry_update` exercises lease expiry followed by repeated telemetry updates with a retained reservation, preserving the settled spending total.

- Rebase integration regressions cover vehicle-session guards before and after number writes and policy-release spending/timer cleanup. Confirmed unplug resets the budget and incomplete measurements; uncertain handoff retains spending (`tests/test_ev_runtime.py`, `tests/test_control_runtime.py`).


## Preconditioning explanations and missed-window evidence

- Planning records manual/occupancy and observation-policy blockers at the decision point and retains legacy candidate rejection counts with measured thresholds (`climate_runtime.py`, `planner_hvac.py`). Candidate evaluation is distinguished from command selection, including final battery-profile rejection.
- `preconditioning.py` joins current planning evidence with ownership and matching execution outcomes. Decision summary and diagnostics expose current status, next start, next step, legacy measurements, and the most recent missed window without changing control authority or safety limits.
- `PlannerStore` persists the pending and last missed windows with plan/outcome writes, preserving immutable save generations. Windows correlate across regenerated plan IDs; applied retries prevent false missed records and clear a recovered same-window record.
- Legacy tariff-tail extensions and shortenings may regenerate the control lifecycle ID. Diagnostics alone retain a bounded preparation descriptor (configuration, mode, target, peak and deadline), update it with same-lifecycle deadline revisions, and reconcile confirmed outcomes or committed preconditioning ownership. Cross-ID outcome matching requires execution inside a saved matching window; existing proof transfers only between complete, overlapping preparation records. Ownership phase start distinguishes preparation from an earlier away-off takeover, and a confirmed replacement's pending descriptor supports restart reconciliation after early coasting shortens its deadline. Plans, rejected/cancelled/uncertain commands and coasting-only acquisition never prove fulfillment. Existing history without the descriptor retains strict matching; missing evidence is not reconstructed from a newer plan. Control identity, tariff qualification, comfort/restoration, manual priority and budgets remain unchanged.
- `test_tariff_tail_replacement_clears_miss_only_after_confirmation_and_reload` reproduces the 20 October audit with a 03:00 cooling preparation, 05:00 peak, changed baseline and 10:00 tail shortened to 07:00 or extended to 21:00 at execution. It verifies outcome and ownership confirmation across reload and expiry; adjacent tests retain failures and isolate different configurations, modes, targets, deadlines, peaks and nonoverlapping execution.
- Review regressions retain confirmation when the replacement starts seconds after an original attempt, including outcomes saved before replacement and restart-time ownership proof; update correlation after same-lifecycle deadline changes; and exercise the real away-off-to-preconditioning ownership transaction followed by peak coasting without an outcome write (`test_original_confirmation_also_fulfills_later_matching_replacement`, `test_same_lifecycle_deadline_revision_updates_replacement_descriptor`, `test_persisted_away_off_takeover_time_does_not_hide_preparation_confirmation`).
- Cross-ID proof retains its original preparation descriptor, bounds and attempt timestamp independently of the latest outcome and the general strict-ID fulfillment flag. Out-of-window or untimed outcomes cannot become transferable proof on refresh/reload, while later failed or late attempts do not erase earlier bounded confirmation. `hvac_control.py` retains the first confirmed preconditioning start for each lifecycle across continuations and coast; this timestamp is diagnostic evidence and does not change control authority, restoration baselines or action limits. Older coasting ownership without a preparation timestamp retains strict matching.
- Before confirmation, equivalent overlapping replacements retain the earliest saved episode start separately from each regenerated action's start. This keeps delayed original outcomes and ownership correlated after multiple tariff-tail changes without retaining an unbounded list of lifecycle IDs or inferring fulfillment from plans (`test_repeated_replacements_retain_the_original_preparation_window`). Different configurations, modes, targets, peaks, deadlines and nonoverlapping windows do not inherit this boundary.
- Future windows replaced or cancelled before their saved episode start do not create missed records or overwrite genuine missed history. A changed future start or preparation descriptor replaces pending bookkeeping even if the lifecycle ID stays the same; an unstarted earlier boundary does not follow a rescheduled start. Harmless future tariff-tail changes retain matching pending episode bounds without implying fulfillment. Refresh removes persisted `window_replaced` records only when their original `recorded_at` demonstrably precedes their saved episode start, including refreshes after that start; unverifiable and genuinely missed records remain. A saved attempt at/after the episode start, or with unknown timing, prevents this cleanup and prevents an older planning snapshot from discarding current pending failure evidence. Matching provisional preconditioning ownership also prevents cleanup/suppression while its command is in flight. Cross-ID matching requires the same preparation descriptor and an issued intent inside the saved preparation window; coasting-only, unrelated or unbounded provisional ownership cannot make a future window missed. This retains correlation for eventual success/failure through cancellation or replacement without treating provisional ownership as fulfilled (`test_older_snapshot_preserves_inflight_preparation_until_outcome`, `test_unrelated_provisional_ownership_does_not_make_a_future_window_missed`). Review regressions cover rejected, failed/uncertain and cancelled outcomes before/at/after start, missing attempt times, concurrent refresh, repeated refresh and store reload (`test_premature_miss_cleanup_preserves_later_or_untimed_attempts`, `test_older_planning_snapshot_preserves_a_concurrent_attempt`). `test_future_tail_replacement_stays_pending_across_refresh_and_reload` reproduces the 23 October audit's seven-hour future scheduling pattern for tail extension/shortening, repeated refresh, store reload, true expiry and separately confirmed execution. Adjacent tests cover changed future timing/configuration/mode/target/peak/deadline, cancellation, the exact start boundary, persisted premature reports and older strict-match history.
- `storage.py` records an optional bounded `attempt_started` marker with matching provisional preconditioning ownership, before any await can clear the ownership during rollback. This prevents refresh/reload in the gap before the outcome write from discarding the original attempt. Equivalent overlapping preparation records retain this attempt boundary; changed configurations remain isolated. The marker never establishes fulfillment or becomes cross-ID success proof. History changes are marked dirty even when ownership itself is unchanged, so the marker is flushed durably. Evidence: the rollback-before-refresh variants in `test_older_snapshot_preserves_inflight_preparation_until_outcome` and `test_unchanged_provisional_ownership_persists_new_attempt_bookkeeping`.
- `tests/test_preconditioning.py` covers blocker recovery, observation policy, hold expiry, forecast/price/lead/rest evidence, planned versus actual control, store reload, repeated refreshes, failed and successful attempts, expired/withdrawn windows, restored ownership, stale-outcome isolation, and attribute bounds. Existing climate/executor/adapter recovery regressions remain part of the full Docker gate.

- Review regressions reproduce concurrent replan/late-outcome correlation, restart between committed ownership and audit writes, coasting-only false positives, post-planning validation downgrade, and the final restoration-target gate. Storage-level tests verify durable readback and immutable prior generations.

- Simultaneous-blocker regressions verify that legacy confidence, manual override, and occupancy reason codes stay aligned with their explanations and move to the remaining blocker when confidence recovers.

### Climate recovery and action allowance lifecycle

- `action_limits.py` and the persistent `action_attempts` ledger account for real/uncertain attempts independently of audit rotation; no-op climate suppression is excluded. Boundary, legacy migration and restart evidence: `tests/test_action_limits.py`, `tests/test_storage.py`, `tests/test_control_runtime.py`.
- Policy-only options updates preserve active ownership and armed state; the existing recovery path remains for safety-sensitive changes. Evidence: `tests/test_coordinator.py` and real Home Assistant service/event/storage lifecycle tests in `tests/test_control_runtime.py`.
- The Resume climate planning service clears manual helper/internal holds under execution/planner locks, replans, and exposes remaining gates. Evidence: `tests/test_services.py`, `tests/test_switch_button.py`, `tests/test_coordinator.py`, `tests/test_control_runtime.py`.
- Climate diagnostics expose allowance usage and the next usable allowance after a cap rejection. Evidence: `tests/test_diagnostics.py`.

- Climate confirmation yields to queued HA state listeners while command attribution remains active; the compatibility suite exercises policy updates, real manual recovery and delayed main shutdown feedback on each supported HA release.

### Confirmed calendar starts and uncertain EV delivery

- `calendar.py` combines current plans with confirmed charging-state timestamps and committed climate phase ownership. `hvac_control.py` persists phase starts. `tests/test_calendar.py` covers replans, fresh wrappers, future windows, stop/restart and missing evidence; `tests/test_executor.py` covers climate phase transitions.
- `ev_optimization.py` retains conservative readiness while accounting for the possible cost/carbon/battery/emergency-budget exposure of continued commands under stalled/unavailable delivery. `ev_telemetry.py` accepts positive measured power over an unchanged cumulative meter for delivery classification. Reproduction and regression evidence: `tests/test_ev_optimization.py`.

### Review regressions for recovery and calendar changes

- `tests/test_executor.py` exercises the retry gate with both compact and full audit records, and climate phase transitions through the real prepare/complete ownership sequence.
- `tests/test_coordinator.py` verifies that Resume waits for deferred execution evidence before reporting blockers. `tests/test_control_runtime.py` uses the real Home Assistant refresh debounce to verify an immediate fresh result during cooldown and an explicit service error when refreshing fails.
- `tests/test_calendar.py` covers confirmed off-state coasting and legacy non-mapping ownership. `tests/test_diagnostics.py` verifies that expired action-cap evidence does not present an exhausted allowance or a nonexistent expiry.

## EV consumption-outage resilience and explicit charging

- Known load outages have bounded model authority, a conservative upper-load margin,
  scheduled automatic starts after normal eligibility checks, and no setpoint increases. Shared reservations remain authoritative;
  unsafe/uncertain reductions stop safely. Evidence: `ev_resilience.py`, `inputs.py`,
  `planner.py`, `executor.py`, `ev_runtime.py`; regressions in `test_ev_resilience.py`,
  `test_inputs.py`, `test_planner.py`, `test_executor.py`.
- Charge now is an explicit expiring economic override with connection, target and
  capacity gates, confirmed command handling and an execution timer. Evidence:
  `coordinator.py`, `button.py`, `__init__.py`, `services.yaml`; service/coordinator tests.
- Invalid samples preserve outage age. One fresh valid reading ends recovery.
  Status and deduplicated interruption notifications explain degraded/blocked charging.
  Evidence: `ev_resilience.py`, `sensor.py`, `plan_presentation.py`, coordinator tests.

- Charge now bypasses refresh debounce and rejects failed refreshes before issuing commands;
  real Home Assistant coverage: `test_charge_now_requires_fresh_evidence_during_debounce_cooldown`
  in `tests/test_control_runtime.py`. Confirmed manual/automatic resumes clear interruption
  alerts and reset recurrence deduplication; executor tests cover both paths.


## Dependency-driven activation and Force Active

- One fresh, safe plan with matching configuration qualifies for activation.
  Automatic control stays requested while blocked. Each enabled area can
  resume independently. The first valid household load sample is sufficient
  at startup and during operation. Restored, invalid, future, stale and
  pre-outage readings cannot complete load recovery.
- **Configuration → Force Active** requests automatic control and reevaluates
  immediately. Only selected areas receive temporary exceptions for forecast
  confidence, coverage and Recorder availability, EV scheduling dwell and
  Enphase profile hold. HVAC equipment cycles, communication rate limits,
  command confirmation, electrical limits, manual holds and plan safety still apply.
  Each area returns to normal checks once ready. Turning Automatic control off,
  reloading, restarting or changing control settings clears the override.
- Provider-directed actions require a current AI schedule. Charge now and
  Off are local requests. An explicit Green charge preference permits local
  scheduling only during provider failure, timeout or unavailability after
  any still-valid schedule expires. Invalid replies grant no authority. A provider outage
  can use the same published revision until its original expiry, provided
  the input identity and selected provider still match.
- Evidence includes `startup_recovery.py`, `coordinator.py`, `ev_resilience.py`,
  `preflight.py`, `ai_runtime.py`, `tests/test_force_active.py`,
  `tests/test_coordinator.py`, `tests/test_ev_resilience.py` and `tests/test_ai_schedule.py`.
- A pending recovery handoff survives failed refreshes and discarded plans until a
  healthy plan commits. A renewed outage cancels it; coordinator regression tests
  verify retries bypass an otherwise unchanged-input cache.

## Recovery visibility and retired device controls

- `recovery_presentation.py` and the **Recovery** sensor in `sensor.py` explain source
  availability, timestamp validity, source age, pending areas, usable areas,
  AI schedule readiness, temporary overrides and elapsed time at the last published snapshot. The coordinator
  retains one runtime AI wait across retries and recovery, verified by
  `test_ai_wait_retains_initial_evidence_after_recovery` in `tests/test_export_limit.py`.
  Mode shows
  Recovering or Active with partial and forced variants where applicable.
- `entity_registry_migration.py` removes only this entry's retired Charge now, Stop charge
  now and Resume climate planning buttons, including renamed entities. Corresponding
  services remain supported.
- Evidence: `tests/test_recovery_presentation.py`, `tests/test_sensor.py`,
  `tests/test_switch_button.py`, `tests/test_ev_control_entities.py`; full Docker gate.

## Single EV charger control

- Config flow exposes one switch or `input_boolean` charger control. Discovery,
  preflight, execution and actuator presentation use that same control for both
  directions; no EV button presses or separate command endpoints remain.
- `entry_data.py` removes both current and legacy separate start/stop keys from
  entry and subentry data. Setup persists the cleanup and removes retired fields
  from saved recovery topology while retaining snapshots and command identity.
  An old command identity triggers a safe stop through the retained charger
  switch; missing or unconfirmed controls retain ownership for retry. Entries
  without a retained switch require reconfiguration and cannot start charging.
- Rejections without dispatch do not consume the rolling EV action allowance;
  legacy missing-control failures are excluded when restoring the attempt ledger.
- Evidence: `test_config_flow.py`, `test_lifecycle.py`, `test_ev_adapter.py`,
  `test_executor.py`, `test_action_limits.py`, `test_storage.py`, and the real
  Home Assistant single-control smoke fixture in `scripts/docker-ha-smoke.sh`.

## Climate lifecycle reliability and provenance

- Dependent main/zone restoration, compatible-bound waits, mandatory off cleanup,
  retained recovery context and version rejection: `hvac_adapter.py`,
  `tests/test_hvac_adapter.py`.
- Exact issued-command feedback with bounded settling and conflicting/manual
  attribution: `coordinator.py`, `executor.py`, `tests/test_hvac_adapter.py`.
- Early-target coasting, stable tariff lifecycle identity, history correlation and
  cycle continuity: `planner_hvac.py`, `hvac_control.py`, `preconditioning.py`,
  `constraints.py`, `tests/test_preconditioning.py`.
- Qualified-only observation cadence and actual early economic revalidation:
  `climate_runtime.py`, `tests/test_climate_engine.py`.
- Measured/estimated/unknown power contracts, chronological rejection counts and
  source-change invalidation: `climate_inputs.py`, `climate_learning.py`,
  `training.py`, `tests/test_climate_engine.py`.
- Independent durable 100-record/30-day audit, deduplication and redaction:
  `storage.py`, `diagnostics.py`, `tests/test_storage.py`.
- Sanitized retained September–October incidents and explicit attribution/exception
  uncertainty: `tests/fixtures/climate/preconditioning_sep_oct_2026.json`.
- Review regressions cover mixed hidden-target/damper restoration without repeated
  main activation, unavailable automation retention, completed recovery cleanup,
  declaration changes preserving unrelated learning, migration of unqualified
  observation counts, and durable compatible/redacted outcome readback after
  general-audit rotation: `tests/test_hvac_adapter.py`, `tests/test_climate_engine.py`,
  `tests/test_storage.py`.

- A second review reproduced and covers head-target feedback that must not hide a
  compatible zone's conflicting change, interrupted-acquisition shutdown despite
  guard failure, completed rollback markers surviving ownership reconciliation
  without replacing or resurrecting a baseline, and declared tariff cadence
  retaining lifecycle identity as forecast gaps fill: `tests/test_hvac_adapter.py`,
  `tests/test_executor.py`, `tests/test_preconditioning.py`.
- Manual supersession retires completed-command expectations through the listener,
  executor markers and explicit override service. Already-restored dependent targets
  complete recovery without main activation, while a pending main change keeps zone
  snapshots until fresh readback: `tests/test_coordinator.py`, `tests/test_executor.py`,
  `tests/test_hvac_adapter.py`.

Full validation remains `scripts/docker-validate.sh`; the exact 100% statement
coverage and reviewed branch limits are unchanged. Automated replay does not
establish live Daikin acceptance; deployment requires authoritative readback of a
naturally eligible complete cycle as documented in `docs/climate-decisions.md`.

Validation on 3 October 2026: `scripts/docker-validate.sh` passed without skip
flags, including 2,536 tests, strict mypy across 79 source files, 17,629/17,629
statements covered (100%), 98.15% branch coverage within the unchanged reviewed
limits, 336 compatibility tests, all replay/schema/history checks, Home Assistant
configuration validation and the packaged Home Assistant entity/service smoke
test. All 17 touched Python modules have complete statement coverage. No release
or live deployment was performed; live cycle acceptance remains outstanding.


### Export conflict recovery and planner lock reliability

- Gateway identity mismatches block Export Limit planning, live preflight and
  reuse of settled reconciliation evidence. A replaced gateway cannot
  earn dry-run readiness credit for the previous plan, even before Planner
  acquires ownership. The companion verifies active
  inventory for each settings read, so a stale row cannot confirm pending
  ownership or a no-write settlement. Automatic retry checks the companion
  capability and reports an upgrade requirement without spending an installer
  check. Loss of verification after the probe or before dispatch stops the
  retry and returns the in-progress check to the allowance, including when a
  tariff gap occurs alongside a verified replacement. The same applies
  when the companion clears its verified snapshot and rejects preparation or
  guarded apply before sending a write. Coverage is in
  `tests/test_export_limit.py` and the companion's
  `tests/components/enphase_ev/test_export_limit.py`. The live-schema gate
  checks both legacy feedback and the v5.3.1 verified gateway payload in
  `tests/fixtures/live_schema/enphase_export_limit_verified_gateway.json`.
- Fresh, unchanged Export Limit feedback can corroborate a previous settled
  reconciliation across planning intervals. Changed or stale feedback, pending
  ownership and invalid timing re-enter reconciliation. An Export Limit deadline
  rechecks settled evidence and shares one refresh with a coincident planning
  boundary even when their callbacks would fire in separate event-loop turns.
  Ordinary observations leave durable cooldown records untouched.
  Guarded recovery dispatch checks the current tariff, time and confidence
  again. Preflight and live write checks skip full-row validation when freshness
  or confidence already blocks an uncached tariff. A 512-row regression in
  `tests/test_export_limit.py` verifies that both paths still reject a malformed
  tail as soon as the tariff becomes eligible. The same module covers the
  deadline paths. `tests/test_export_limit_cooldown.py` covers reuse, invalidation
  and retention of active or owned timing across remaps. It also confirms that
  a remap after a forward jump, pruning, and clock correction cannot bypass
  either the five-minute minimum or a longer saved command cooldown, whether
  the original mapping is restored before or after the correction. The
  `export_tariff_conflicting_cadence.json` live-schema fixture checks that
  contradictory cadence fields block Export Limit write evidence even when the
  ordinary forecast parser could use the valid alias. The
  `export_tariff_conflicting_cadence_spellings.json` and
  `export_tariff_cadence_integer_overflow.json` fixtures exercise raw field
  spelling conflicts and overflow before either can hide a contradiction. The
  `export_tariff_cadence_fractional_string.json` and
  `export_tariff_cadence_subnormal_string.json` fixtures confirm that decimal
  cadence metadata stays exact through the write check. Oversized numeric
  timing records on an inactive identity cannot block a different mapping.

- `coordinator.py` admits one entry-owned export reconciliation job without awaiting it during routine refreshes, even when the command lock is idle. Freshness, authority, durable reservations and cooldown still apply. A stable completion opens readiness and requests one fresh plan. Cancellation, failure or changed feedback leaves readiness closed. A pending export check does not veto an already-planned HVAC release. `storage.py` avoids queuing a no-op flush during batched input collection while retaining the final durability barrier. `tests/test_coordinator.py` and `tests/test_storage.py` exercise slow work, coalescing, stale configuration, cancellation and teardown. Climate override mutations use command then planner ordering, release both locks before requesting refresh, and keep helper failures actionable. `task_lifecycle.py` drains command then planner work before final unload restoration.
- `enphase_export_limit.py` automatically adopts fresh, settled external feedback and retires a superseded baseline. Existing `external_export_limit_conflict` pauses migrate on reconciliation; unsupported-control and Unconfirmed pauses survive external changes until explicit resume, along with service rejections that cannot be recovered automatically. New tariff commands capture the new baseline; in-flight upstream requests, stale feedback, replaced targets and unconfirmed planner commands still block unsafe duplicate writes. `tests/test_export_limit.py` covers these transitions, late confirmation with and without slew changes, failure pause preservation and external changes during restoration.
- `plan_presentation.py`, `sensor.py` and `diagnostics.py` expose stale planning and current export blockers independently of input health. Planning boundary callbacks publish clock-dependent status without waiting for a refresh. `tests/test_sensor.py` covers exact freshness limits and blocked intent; the full `scripts/docker-validate.sh` gate includes all regressions.

- Docker test and environment-report runners bootstrap pinned pytest/coverage tools with `scripts/install-test-dependencies.sh` and `tests/requirements.txt`. Both quality-scale workflows and coverage jobs use the same bootstrap; stable and minimum-version compatibility remain required. `tests/scripts/test_select_ci_checks.py` verifies that test-tool changes select all dependent CI checks. Fresh stable-image reproduction and the full Docker gate verify the missing-pytest regression without relying on a cached development image.

### Delayed device feedback and EV execution deadlines

- During cooling preconditioning, `coordinator.py` recognizes the exact delayed
  bounds adjustment for a zone whose thermostat and paired damper stay Off.
  The head readback and captured old zone target must agree with the issued
  command. `executor.py` retains superseding head, zone and damper write evidence
  even when a write fails. `tests/test_coordinator.py` replays both completion
  directions at 60 and 121.408 seconds and verifies that explicit user or automation
  changes, conflicting targets and superseded writes still take precedence.
  The same checks apply after reloading an uncertain command from current or
  older persisted data.

- Confirmed main-temperature commands retain exact coupled-zone bounds clamps for
  150 seconds after their first confirmation, capped at three minutes after issue.
  Direct and unconfirmed feedback remain limited to the original two-minute
  window. `tests/fixtures/hvac/delayed_zone_clamp.json` preserves sanitized timing
  from the 121.4-second live event; `tests/test_coordinator.py` checks attribution,
  target/mode/auxiliary conflicts, expiry, cancellation, supersession, repeated and
  late confirmations and no-op refreshes. Additional regressions cover polling
  jitter, both clamp directions, temporary null/unavailable telemetry with retained
  targets, exact recovery from captured/owned targets, combined and split mode
  feedback in either order with transaction-local confirmed activation proof,
  related activation parent contexts after short-cache expiry, rejection of
  unrelated activations and target-first conflicts, harmless newer measurements,
  current head/zone conflicts and explicit attribution. Supersession regressions
  exercise later zone/switch off and mode changes, subsequent adapter transactions,
  issue-order ties, unconfirmed and failed reactivation, bounded history, unrelated
  zones and valid subsequent activation. Dispatch errors retain supersession
  markers without reviving retired proof. Missing
  historical targets, unconfirmed/failed/superseded activations and expired
  expectations remain excluded. `tests/test_control_runtime.py` executes
  real HA services/events and verifies retained ownership, suppressed automations
  and subsequent explicit user override. This is repository validation, not live
  deployment acceptance.
- `executor.py` retains an accepted HVAC command's original two-minute feedback
  expectation after a readback timeout. `tests/test_coordinator.py` replays delayed
  temperature feedback during a mode retry through the real executor callback and
  state listener, including conflicting/user/automation feedback, expiry,
  cancellation, service failure and supersession.
- `ev_adapter.py` enforces a start's charging lease across confirmation and retries,
  requiring a safe stop after a dispatched command expires. `tests/test_ev_adapter.py`
  and `tests/test_executor.py` cover expired authority, late feedback, uncertain
  compensation and retained recovery ownership/capacity.
- `ev_telemetry.py` prefers authoritative `sampled_at_utc` over HA report timestamps.
  `tests/test_ev_telemetry.py` and its sanitized Enphase payload fixture cover cached,
  invalid, stale and future samples and conservative spending; power-limit
  confirmation uses the same timestamp contract.
- Fresh observed EV draw raises grid reservation high-watermarks, including when
  it contradicts a previously confirmed limit. The coordinator persists increased
  capacity under the command lock and forces a refresh even below the usual
  material-change threshold. `tests/test_control_runtime.py` and
  `tests/test_coordinator.py` check grid-limit enforcement, retained capacity on
  lower/unavailable feedback, queued shutdown and persistence across reload.
  Regressions also cover a transient save failure preserving the safety refresh,
  observed increases surviving rejected-start rollback without retaining unissued
  requested load, and confirmed reductions retiring old physical peaks.
  Confirmations are reconciled before notification and ledger awaits; real HA
  transaction regressions retain newer, higher power through those waits and
  subsequent unavailable telemetry, persistence and reload.
  Nested HA event dispatch regressions preserve a queued peak followed by zero or
  unavailable telemetry, while an older queued peak cannot undo a newer confirmed
  reduction or recreate a released reservation. Power-limit outcomes retain the
  actual confirmation sample timestamp for this ordering boundary.
  No live device acceptance or savings are implied by these regressions. The
  complete gate remains `scripts/docker-validate.sh`.

- Six-hour consumption resilience: source sampling timestamps determine numeric freshness, and the persisted original outage deadline survives stale publications, sentinel changes and reloads. Legacy positive settings below six hours migrate once to 360 minutes (config-entry minor version 2). Scheduled EV starts use conservative forecast capacity while retaining device, tariff, SOC, recovery and current-limit checks. Evidence: `tests/test_inputs.py::test_six_hour_fallback_survives_stale_publications_and_reload`, `tests/test_lifecycle.py::test_migration_upgrades_legacy_fallback_once`, and `tests/test_ev_resilience.py::test_scheduled_start_uses_conservative_capacity_during_extended_fallback`.
- Daikin mode recall: a sanitized 17 October device-feedback fixture covers the requested cooling mode restoring its remembered 24°C target after 7.27 seconds, before the separate 19°C command. The observed 7.27-second sequence included an intervening retry and does not prove a 15-second timeout sufficient. Confirmation now waits 30 seconds initially, then requests read-only coordinator refreshes every 30 seconds within the original 180-second issue deadline. Accepted-but-timed-out writes are reconciled without duplicate retries; uncertainty and original restoration settings are persisted before dispatch, and reload recovery settles the original command before restoration. Bounded remembered-target classification rejects explicit users, external parents, standalone target changes, expired expectations and superseded targets. Evidence: `tests/test_coordinator.py::test_live_daikin_mode_recall_does_not_create_false_manual_override` and `tests/test_hvac_adapter.py::test_mode_recall_waits_for_live_daikin_delay_before_setting_target`.

- Bounded Daikin reconciliation regressions cover delayed mode readback followed by a separate target, uncertain service timeouts, offline and blocked refreshes, expiry without duplicate writes, prompt manual supersession, and reload handling for mode/target/on/off commands (`tests/test_hvac_adapter.py`). Executor tests prove the original baseline and deadline survive reload and expired, future or malformed evidence grants no feedback authority (`tests/test_executor.py`); diagnostics expose outstanding command evidence (`tests/test_diagnostics.py`). A late confirmed acquisition starts its control lease from confirmation rather than issue, and operator disarm still restores physical settings before reporting failed disk persistence (`tests/test_control_runtime.py`).

- Review regressions prove that synchronous and queued main changes during an intent flush prevent on/mode/scalar/range dispatch and create no false issued/confirmed audit evidence. Restoration distinguishes a main change, a sibling-zone change and the restored zone's own supersession; a zone override cannot count an unapplied main shutdown as confirmed. Multi-zone acquisition retains the first uncertain target until readback, and zone-triggered manual rollback reconciles an accepted mode write before restoring its original baseline (`tests/test_hvac_adapter.py::test_review_manual_change_during_intent_flush_prevents_dispatch`, `test_review_zone_override_cannot_confirm_an_unapplied_main_shutdown`, `test_review_zone_restoration_respects_only_its_own_supersession`, `test_review_multiple_zones_never_replace_an_unconfirmed_command`, `test_review_manual_zone_change_settles_main_intent_before_rollback`).

- Pending HVAC ownership reconciliation copies command uncertainty from the current durable control state when acquisition rollback or release fails, including exceptions and per-device safe-state restoration. It preserves original main/zone baselines while preventing both loss of a new intent and resurrection of a retired one (`tests/test_executor.py::test_review_failed_acquisition_uses_current_command_uncertainty`, `test_review_failed_release_uses_current_command_uncertainty`). Reload restores the original transaction identity, captured zone targets and a bounded activation history with parsed source timestamps. JSON round-trip regressions preserve exact delayed coupled feedback with missing prior targets while rejecting user attribution, unrelated parents, wrong targets, expired deadlines and superseding off commands (`tests/test_coordinator.py::test_review_pending_feedback_survives_json_reload_with_activation_proof`). Malformed activation history grants no authority.
- The interrupted AirBase Off handoff replay in `tests/test_daikin_memory.py` preserves the full owned zone verification set after feedback loss, retains one mode-aware attempt across serialization, skips writes while unavailable, permits shutdown after active feedback returns, and confirms matching inactive memories and zone power without rearming the scheduler guard or waking the head. See [HVAC restoration recovery](hvac-restoration-recovery.md).

- Scheduler guard expiry (18 October 2026): `hvac_adapter.py` checks finite timer
  and scheduler-flag coverage before climate, configured zone and automation
  writes. It covers the original 180-second command lease plus a 10-second
  classifier interval, with upward rounding and one second of timer-service
  margin; polls and refreshes with no service writes never renew it, and reload
  recovery retains the original deadline.
  Longer active shared timers are reused; no completion/failure/cancellation path
  clears or cancels shared coverage. Missing expiry or failed helpers block
  ordinary writes; the existing exception-only shutdown still attempts the guard
  and preserves independent off cleanup for a previously-off head.
  `tests/test_hvac_adapter.py` uses a controlled-time external classifier model
  (target trigger 3 seconds, mode trigger 5 seconds, ambiguous settling 3 seconds,
  both scheduler helpers required, explicit-user priority). Its negative control
  reproduces the old 30-second expiry fault. Regressions cover delayed 24-to-19 C
  readback, coupled 24-to-21 C zone clamps near the 180-second deadline, service
  timeouts, explicit-user supersession, sequential writes, longer shared timers,
  helper failures, expiry, cancellation and reload. The original incident trace
  had rolled out; the model follows the inspected classifier configuration and
  retained timeline, rather than claiming that exact trace was captured.

- Guard review regressions (`tests/test_hvac_adapter.py`) reproduce recovery guard
  failure with a previously-off head and an accepted mode still in flight,
  cancellation during guard setup before climate dispatch, and repeated no-op
  refreshes with a disabled automation reporting `current: 0`. Recovery still
  reconciles the accepted command before compensation, pre-dispatch cancellation
  retires unsent uncertainty, and an explicitly idle automation receives no
  repeated stop/guard writes. Missing or positive action counts still require
  `stop_actions`, preserving the running-automation safety boundary.

- Recovery guard latency is charged to the original command deadline before
  inspecting state. Every readback predicate enforces that immutable deadline,
  including queued state delivery after guard setup. A controlled eight-second
  remaining lease confirms feedback
  read at seven seconds, but rejects matching snapshots first read exactly at
  eight seconds or after a twelve-second helper wait. Already-expired recovery
  grants no confirmation authority and no guard renewal. Both mode and turn-on
  recovery reject feedback queued across expiry after a valid guard wait. Regression:
  `tests/test_hvac_adapter.py::test_review_recovery_guard_setup_cannot_confirm_past_original_deadline`.

- Assumed HVAC state cannot establish capability, dispatch authority,
  a confirmed command or mode cycle, an isolated coast, a calendar start,
  or an operating interval for thermal learning.
  Head-only away shutdown and continued ownership depend on observed head
  feedback. An unowned assumed zone remains visible in input diagnostics.
  A telemetry gap preserves earlier observations and original restoration
  settings. A concrete change with fresh user attribution still establishes
  manual intent. A refused command retires its unsent intent. A locally refused
  Off restoration returns with ownership pending for retry. A dispatched stop
  that times out can still settle on observed Off (`tests/test_hvac_cycle.py`). If assumed
  feedback prevents every actuator write, AirBase recovery retains its
  restoration attempt and the exact owned baseline. Regressions cover
  discovery, the HVAC adapter and coordinator, the calendar, mode cycles,
  independent zone control, AirBase recovery, and thermal learning.
  [Control behavior](planning-and-control.md#availability-and-manual-overrides) ·
  [Home Assistant 2026.12 review](ha-2026.12-compatibility.md)

- `test_optimistic_user_intent_supersedes_pending_work_once` covers a fresh
  assumed Off during an outage, immediate head or zone supersession, and a
  single retained override through an unattributed provider recovery.
  The same fixture covers removed state and missing setpoint feedback.
  `test_outage_feedback_does_not_reuse_old_user_context` covers inherited and
  already handled contexts in repeated unavailable and assumed reports.
  `test_late_stop_feedback_starts_rest_from_the_observed_stop` covers delayed
  reconciliation and adapter confirmation after an attribute poll, same-mode
  recovery from assumed feedback, and preservation of the confirmed boundary
  on repeat reports and reload. Reload of a pending stop with no observed
  transition evidence uses the first available observed snapshot.
  `test_hvac_listener_captures_observed_stop_before_later_attribute_poll`
  covers the first refresh and steady-state listeners, including a poll or
  assumed report whose previous snapshot supplies the earlier observed stop.
  `test_first_refresh_preserves_manual_off_during_hvac_outage` covers manual
  Off and concrete setpoint changes during configuration reload and the
  handoff to normal listeners. `test_first_refresh_persists_all_user_hvac_edits_before_release_or_cleanup`
  covers a queued initial plan and multiple user edits waiting for command
  ownership through successful setup, failure and cancellation, including a
  late edit accepted as the handoff worker exits and a transient save failure.
  `test_shutdown_persists_queued_manual_hvac_handoff_before_restoration` covers
  accepted head and zone edits waiting for the command lock as unload begins,
  multiple edits queued before the first release, and an edit arriving while
  EV restoration is in progress. It also covers safe-state, scoped, and direct
  HVAC restoration after a failed supersession save. The first-refresh
  fixture verifies that a replacement coordinator retries unsaved scopes.
  `test_manual_hvac_handoff_blocks_stale_plan_after_an_await` exercises the
  command guard after an EV safety stop, a continuation audit, and a capability
  check. An HVAC handoff leaves evaluation and cleanup available for other assets.

## Zone feedback and adaptive thermal preparation

- Zone temperature selectors preserve advanced mappings; `zone_temperature.py` applies mapped comfort and target checks in both policies.
- `thermal_learning.py` bounds per-source heating/cooling/passive observations, distinguishes readiness from enabled learning, and shares adaptive timing across fallback and economic search.
- Base and learned-maximum leads share the 0–360-minute selector/backend limit in `const.py` and `config_flow.py`; the maximum must be at least the base. Defaults remain 90/180 minutes, existing saved values are preserved, and zero base disables preparation. `tests/test_config_flow.py` covers form acceptance, saved options on reopen, unrelated edits, defaults and invalid limits; `tests/test_control_runtime.py::test_extended_preconditioning_options_survive_home_assistant_restart` verifies real Core entry persistence for 240/240 and 360/360 across restart. `tests/test_planner.py::test_configured_base_lead_schedules_full_fallback_before_tariff_boundary` verifies a full 240-minute fallback from 12:00 to a qualified 16:00 boundary with mapped room feedback and unready rates. `tests/test_zone_temperature.py::test_extended_base_lead_preserves_directional_readiness` covers heat/cool readiness and disabled learning through 360 minutes; economic, lifecycle and measured-energy qualification regressions remain in the full Docker gate. See `docs/climate-decisions.md` for configuration and evidence limits.

- Review regressions reject opposite room comfort boundaries before fallback or economic takeover, including retained economic schedules; failed explicit comfort helpers and invalid mappings cannot inherit raw-head/global feedback. Both search grids respect the hard maximum, extended leads qualify prices over the expanded window, and zero-duration qualified preparation is skipped. Dated thermal and measured-load evidence expires individually before readiness is evaluated (`test_review_*` in `tests/test_zone_temperature.py`; economic boundary/grid cases in `tests/test_climate_engine.py`).

- Further review regressions use sensor-report clocks rather than planner refresh time, reject pre-regime readings and excessive report gaps, preserve qualified measured watts with temperature learning disabled, and expose separate electrical readiness. Fallback coast and maintenance projections respect each room's own drift and comfort band; economic search covers candidate-specific deadlines rather than assuming the end of the horizon (`test_second_review_*` in `tests/test_zone_temperature.py` and `tests/test_climate_engine.py`).

- Shared-unit electrical learning combines every mapped room's qualifying measured-power evidence, deduplicates report instants and enforces five-minute spacing with the existing 96-sample/14-day bounds. Off or unavailable rooms cannot hide another room's qualified electrical evidence, and multiple rooms cannot inflate the shared sample count (`tests/test_zone_temperature.py::test_third_review_shared_power_is_independent_of_room_order`, `test_third_review_shared_power_samples_are_not_duplicated_by_rooms`, `test_third_review_staggered_load_windows_keep_spacing_and_bound`).


## Stable tariff planning and isolated HVAC configuration recovery

- `planning_grid.py`, `inputs.py`, `forecasts.py`, `load_forecast.py` and `models.py` preserve native tariff UTC boundaries and exact current/tail durations. Energy and thermal paths consume those durations; unchanged forecasts keep their climate lifecycle identity. Evidence: `test_native_tariff_boundaries_and_lifecycle_do_not_drift_with_refresh`, `test_native_grid_retains_partial_intervals_and_exact_horizon`, and `test_partial_intervals_do_not_overestimate_energy_or_horizon`.
- `coordinator.py` and `__init__.py` handle HVAC policy and room-feedback changes without restoring unrelated ownership; actuator/global safety changes retain guarded recovery. Evidence: `test_climate_policy_edits_preserve_export_ownership_and_pending_confirmation`, `test_zone_feedback_mapping_change_releases_only_hvac_and_refreshes_sensor_listener`, and existing configuration-reload and safe-mode tests.
- `calendar.py`, `calendar_history.py`, `preconditioning.py`, `thermal_learning.py` and `plan_presentation.py` distinguish planned phase duration, command eligibility, independently confirmed history, unknown fallback finishing temperatures and pending gateway feedback. Evidence: phase-duration and discrete-release tests in `tests/test_calendar.py`, stable-timing diagnostics in `tests/test_planner.py`, and calendar-history persistence regressions.
- Operator behavior and live-evidence limits are documented in `README.md` and `docs/climate-decisions.md`. The required complete validation remains `scripts/docker-validate.sh`; source validation is separate from HACS installation and live acceptance.
- Interval-consumer review regressions cover split daylight EV coverage (`tests/test_planner.py`), actual pre-window charging capacity (`tests/test_ev_optimization.py`), elapsed PV calibration leads and full-horizon training snapshots (`tests/test_inputs.py`, `tests/test_forecast_calibration.py`), and persisted climate baseline ends with invalid-evidence rejection (`tests/test_climate_engine.py`).
- Further review checks duration-weighted tariff/PV/weather confidence, partial point inputs and exact household-load coverage (`tests/test_inputs.py`, `tests/test_forecasts.py`). Calendar regressions verify label upgrades coalesce running or archived confirmed climate phases without merging different phase UIDs (`tests/test_calendar_history.py`).
- `tests/test_forecasts.py::test_forecast_coverage_thresholds_use_exact_elapsed_duration` verifies exact eight/twelve-hour qualification and one-second shortfalls with uniform intervals and tariff boundaries split by one second. `forecasts.py` accumulates timedeltas before conversion, preserving the existing safety thresholds without floating-point misclassification.


### Vehicle-side EV charging refusal

`ev.py`, `inputs.py`, `ev_telemetry.py`, `coordinator.py`, `planner.py` and
`executor.py` distinguish vehicle refusal from EVSE withholding and preserve a
session/topology-scoped wait across compensation and reload. `ev_adapter.py`
checks before writes, stops confirmation/service-error retries, and requires
stateful off readback for safe compensation. `ev_resilience.py` exposes waiting
and measured SOC target status separately; diagnostics retain bounded refusal
provenance. `action_limits.py` / `ev_runtime.py` count real commands while excluding
no-command waits. Charge now returns an expected waiting status without a running
override. No target completion, metered energy or savings are inferred from refusal.

Evidence: refusal regressions in `tests/test_ev_adapter.py`,
`tests/test_ev_optimization.py`, `tests/test_ev_telemetry.py`, `tests/test_planner.py`,
`tests/test_executor.py`, `tests/test_ev_resilience.py`, `tests/test_services.py`
and `tests/test_storage.py`. Existing stop/backoff, capacity, lease and power-limit
restoration tests remain required. The full gate is `scripts/docker-validate.sh`;
physical acceptance remains separate as described in `docs/ev-scheduling.md`.

Review regressions additionally cover rejection before capacity/lease dispatch,
unconfirmed manual outcomes, preservation of original evidence on blocked manual
attempts, repeated refusal through verified unplug/replug and independent new
session refusal, exclusion of stopped `Finishing` feedback from positive reset
proof, and refusal metadata through failed power-limit writes in manual and
automatic execution. These preserve the original power-failure audit/pause,
reservation and ownership recovery contracts.

Further review evidence: `tests/test_executor.py` covers refusal storage failures
before scheduled and substituted safety stops, unplug-policy release without a
disconnected sample, and newer refusal during ownership writes. `tests/test_vehicles.py`
covers delayed unplug reconciliation after a new session has already refused.
The refusal stays in memory on telemetry write failure; durable recovery remains
subject to storage availability. Existing ownership/billing boundaries are retained.

Timestamp reset review: `tests/test_ev_telemetry.py` and `tests/test_executor.py`
verify that older cached charging feedback and invalid authoritative timestamps
cannot clear a newer refusal through telemetry or manual start confirmation.
Valid charging evidence at or after the refusal remains an allowed reset.

### Independent zone completion

- Automatic and Observe subset fallback eligibility distinguishes an existing tariff preparation/coast cycle from away-off ownership. `tests/test_zone_control.py` exercises real away-preconditioning candidates before and after economic activation and preserves explicit Legacy behavior.
- `zone_control.py` requires explicit switch/thermostat pairs, registry controller ownership, fresh mapped room inputs and installer-verified exact safe open sets. Unsupported topology retains the existing shared-unit comfort handoff; no sensor/name/area inference establishes airflow.
- `planner_hvac.py`, `zone_temperature.py` and `hvac_adapter.py` independently pause completed heat/cool zones, persist intent before writes, reopen after 0.3°C and ten minutes, confirm new paths before closure, retain airflow through head-off coast and avoid target writes to paused aliases.
- `hvac_control.py` and `executor.py` preserve original per-zone/head/automation baselines across subsets and recover failed confirmations through the established ownership transaction. Confirmed pause times survive stale queued plans; manual alias supersession durably retires both controls before release writes. Restoration retains paired power for hidden-target retries and leaves an already-correct running head untouched. Coordinator feedback accepts bounded paired off/null transitions while preserving explicit manual changes.
- `climate_runtime.py` refuses unvalidated economic subset predictions, preserves fallback releases in Observe, and treats hold-only state as unowned for the ever-active guard; `thermal_learning.py` separates actual physical zone regimes. Diagnostic evidence reports per-zone states, source freshness, targets, dwell and unsupported topology.
- Deterministic evidence: `tests/test_zone_control.py`, plus existing zone-temperature, adapter, coordinator, executor, economic and constraint suites. Full acceptance requires `scripts/docker-validate.sh`; manufacturer airflow and physical/live readback remain separate operator acceptance.
- Further review regressions reject unknown damper power before and after intent persistence, require a stopped head and retained ownership while actuator feedback is unavailable, and preserve independent switch recovery through main/sibling manual overrides without overwriting that exact zone's superseding state (`tests/test_zone_control.py`).
- Deferred off-head recovery retains paired actuator baselines both when their power already matches and after partial switch progress. Regressions use fresh adapters for repeated deferred attempts, then verify hidden-target restoration and exact original power after normal operation resumes; missing power baselines never grant actuator ownership (`tests/test_zone_control.py`).
- The same recovery covers a manually superseded main baseline: under an already-active head, only explicitly owned zone pairs are restored, with no head mode/target commands (`tests/test_zone_control.py`).
- User-head recovery opens only unfinished pairs whose saved targets fit the published bounds. Regressions verify no zone/guard churn for incompatible or invalid bounds, later recovery after compatible feedback, independent eligible-sibling progress and no reopening of already-restored targets (`tests/test_zone_control.py`).


## Cooling equipment compensation and thermal evidence retention

- `config_flow.py` exposes bounded physical-zone cooling equipment offsets, updating paired aliases while preserving room sensors, comfort helpers and other mappings. `climate_inputs.py` validates −2 to 0°C in 0.5°C steps and requires explicit independent topology for nonzero compensation.
- `zone_control.py` keeps room completion targets separate from equipment targets, raises the shared head above the coldest active zone target only as needed to fit all active zone targets within ±2°C, retains pause/hysteresis/dwell behavior and rederives intent before I/O. `tests/test_hvac_equipment_learning.py` verifies 17°C and 21°C zone writes at a 19°C head and refusal when the targets have no common head setpoint. `constraints.py` verifies the current compensated room and airflow intent before accepting an equipment target outside room bounds. `preconditioning.py` reports the room preparation target.
- `hvac_adapter.py` checks live mode/bounds/step availability, confirms the shared head before sequential zone writes, rechecks after command persistence, preserves inactive/hidden-target exclusions, original baselines and user supersession. Independent subset economic authority remains unqualified in `climate_runtime.py`.
- `tests/test_daikin_memory.py` verifies compensated 17°C and 21°C zone writes at a 19°C head when starting from Off, continued cooling after either room reaches its target, and restoration of the original cooling setpoints and power states.
- `thermal_learning.py` separates static source identity from stable physical regimes. Transitions reject spanning observation windows without erasing compatible evidence; current-regime selection, source-specific invalidation, 12-window/60-minute readiness, distinct nonoverlapping 5–30-minute sensor windows, 96-window bounds and 14-day expiry remain enforced. Old transient-key evidence requalifies once because its historical windows have no recoverable stable regime attribution.
- Deterministic regressions: `tests/test_hvac_equipment_learning.py`, `tests/test_zone_control.py`, `tests/test_zone_temperature.py`, `tests/test_constraints.py` and `tests/test_preconditioning.py`. Real `PlannerStore` save/load with JSON serialization proves model retention, repeated Bedroom cycles select matching rates, and a source change preserves other-room history.
- Acceptance gate: `scripts/docker-validate.sh`. Repository evidence does not establish deployed configuration, compressor operation, actual room comfort, airflow or measured savings. This patch authorizes no live changes, reload or restart.

- Review regressions in `tests/test_hvac_equipment_learning.py` preserve thermostat-only alias offsets through a form save and verify compensated calendar/action text distinguishes the 21°C room goal from the 19°C shared equipment setpoint (`config_flow.py`, `calendar.py`, `plan_presentation.py`).

- Second-review mode-transition regressions in `tests/test_hvac_equipment_learning.py` verify cooling can be selected from heating or an off head despite different prior-mode bounds/steps, reject a target invalid in confirmed cooling feedback before dispatch, and restore the original mode and target (`hvac_adapter.py`).


## Prospective thermal-regime selection

- Matching partial-zone timing requires active-mode evidence only for rooms explicitly open in the validated proposed intent. `thermal_learning.py` reports `preparation_active`, leaves closed-room active rates and finishing predictions unknown, and separates active-rate readiness from finishing-temperature knowledge. `planner_hvac.py` aggregates only active qualified rates and preserves unknown finishing estimates through new/owned lifecycles and coast-load projection. `tests/test_prospective_thermal.py` trains real observation windows with one closed room, covers heating/cooling and paired aliases, checks subset-change rejection, and verifies cooling fallback preparation extends beyond 90 minutes without inventing a closed-room forecast. `tests/test_hvac_demand.py` verifies an unknown room cannot inherit a shared target or claim coast reserve even with qualified passive rates. The full `scripts/docker-validate.sh` gate remains required.
- `thermal_learning.py` preserves version-3 histories and records versioned structured operating conditions on new windows. Candidate selection binds the mapped sensor and head controller to the current explicit topology, exact open subset, mode, shared-head target and active-zone equipment targets. It uses `zone_control.desired_fields(record=False)` to evaluate the same intent without changing ownership, diagnostics or equipment. `climate_inputs.py` carries the configured head identity; `climate_optimizer.py` evaluates timing separately for each candidate target and deadline. Fallback uses the same selector and cannot recover an incompatible current-regime aggregate after candidate qualification fails.
- Current observed-regime readiness and measured electrical evidence retain their existing selection. Retained qualified regimes are reported separately with structured-window counts; candidate timing reports proposed conditions and compatible rates. Opaque older windows are retained and can describe the observed regime, but only new structured matching windows can grant prospective authority. There is no relabelling or pooling across incompatible regimes, and no manifest version bump.
- `tests/test_prospective_thermal.py` trains deterministic distinct sensor observations, serializes the model, then verifies heating/cooling candidates while the head is off, aliases, compensated equipment targets, fallback planning and target-specific economic search. It rejects incompatible sources/controllers/topology/subsets/setpoints, unsupported or blocked intent, missing/legacy/unknown metadata, disabled learning, expired/future/mixed and insufficient evidence. Existing transition, 12-window/60-minute, 14-day expiry, 96-window retention, manual override, restoration, airflow, confirmation and minimum-cycle regressions remain required in `scripts/docker-validate.sh`.
- This follows the 24 October 2026 offline audit reproduction; it does not establish a historical counterfactual or physical-device acceptance. The audited live base/maximum were 240/240 minutes, so no changed start time that day is claimed. No live Home Assistant or credentials are needed by these regressions. Legacy opaque evidence must acquire structured observations before prospective adaptation becomes ready.


### Disabled-zone target recall during owned restoration (30 October evidence)

- The sanitized `tests/fixtures/climate_feedback/disabled_zone_mode_recall.json`
  records head cool/17 to heat/19 followed by Bedrooms off/19 to off/20.
  The release trigger was `hvac_expensive_period_ended`; archived forecast data
  does not establish that release timing itself was defective.
- `coordinator.py::_matches_disabled_zone_mode_recall` classifies this concrete
  target change separately from availability feedback. It requires an issued,
  transaction-scoped heat/cool restoration, a different captured prior head mode,
  a captured off zone with the exact previous numeric target, live head mode and
  target, current zone feedback, and the existing Daikin head +/-2 C bounds.
  Confirmed head readback must still match. The maximum window is 120 seconds
  from original issue (also capped by the command deadline), including reload
  reconciliation. A refresh or repeated confirmation cannot renew it.
- Only one recalled target per zone/command is recognized. A new target, zone
  power/mode or auxiliary-setting change, unrelated parent/user context on the
  event or current states, failed/cancelled command, uncertainty compensation,
  missing/contradictory readback, or superseding head/zone/alias command cannot
  gain this authority. Superseding entity IDs are retained on older head-mode
  evidence even when the later command fails and leaves the live command cache;
  failure, a refresh or a new transaction cannot revive that zone/alias recall.
  Unrelated zones retain their own recognition. Without a changed live head mode,
  causal proof is absent.
  Unattributed matching feedback inside this bounded window remains an inference;
  telemetry alone cannot distinguish every simultaneous physical intervention.
- `tests/test_coordinator.py::test_disabled_zone_remembered_target_during_owned_restoration`
  covers pending/completed release, delayed polls, both modes, JSON reload,
  attribution, expiry, repeated samples/edits, failures and retirement (including
  failed later head-target/zone-target/zone-mode/alias commands, refresh and
  cross-transaction retirement). The real
  HA event/service regression
  `tests/test_control_runtime.py::test_owned_release_recalls_disabled_zone_without_manual_override`
  runs the adapter/executor release, verifies captured head/zone targets and
  unchanged baselines, completes shutdown/zone/schedule restoration, and checks
  subsequent execution remains free of the false manual-override blocker.
  Simultaneous explicit zone mode/target, head target and automation changes
  still supersede pending work.
- This patch changes classification and retains sanitized confirmed readback in
  the in-memory command cache. It grants no device-control authority and makes
  no change to room demand, topology, airflow, minimum-cycle, completion or
  restoration gates. It retains PR #148 availability behavior and is separate
  from PR #149 mode-specific restoration-baseline reversibility. The full gate
  remains `scripts/docker-validate.sh`. Repository simulation does not establish
  deployed behavior, physical actuation, blocked cooling duration or savings.

### Refresh lifecycle timing and command contention

- `refresh_timing.py` owns one bounded elapsed-time context per refresh. `coordinator.py` partitions lock waits, export reconciliation, inputs/fingerprint preparation, executor planning, post-plan work, final delayed-save flush, post-refresh work and residual time. Compatibility aliases are separate from the exclusive accounting. Attributable request/debounce age is outside the refresh total; planner executor queue/work details are reported only when the worker completes. Exceptions and cancellation close the current phase without borrowing another task's data. Successful refresh accounting occurs after storage flush and execution admission.
- Busy command authority creates at most one deferred export reconciliation job. Planning bypasses only the wait, never device command serialization or durable ownership/readback. Pending reconciliation disables export readiness and fingerprint skips; execution admission fails closed under the command lock. Completion invalidates pending-era plans and requests coalesced fresh planning; errors retain the runtime gate until a normal refresh retries. Target changes are reread after command acquisition; shutdown drains the entry-owned job without cancelling an in-flight transaction. There is no retry loop or interval increase.
- `tests/test_refresh_timing.py` covers controlled phase durations, flush failure, cancellation, teardown, concurrent refresh attribution, child-task isolation, command wait versus work, coalescing, failed/cancelled recovery, changed targets, shutdown draining, blocked execution, both competing queue orders and the just-released lock with an older admitted waiter. `tests/test_export_limit.py` exercises deferred confirmation, manual intervention, restoration without duplicate dispatch, unavailable/stale feedback, target replacement and storage failure using the real export controller. Existing lifecycle, manual override, generation, uncertain-command and durability regressions remain required.
- Unrelated telemetry preserves the scheduled reconciliation completion refresh and its trigger. The follow-up can use that completion once while export inputs match (`tests/test_refresh_timing.py`). Later refreshes can reuse settled reconciliation while newer fresh readbacks agree with saved settings and timing. The first refresh after completion uses the newest published readback and reopens reconciliation for backward readbacks or invalid timing. An ownership-only change invalidates reuse even if gateway feedback is identical. A readback that changes and returns during an ownership save keeps readiness closed until the saved expectation agrees with live settings (`tests/test_export_limit_cooldown.py`). Export-only startup recovery waits for reconciliation before both validation and activation and can join an existing worker. `tests/test_export_limit.py` exercises both phases with real planning and preflight checks.
- The Automatic Control switch and Arm Production Control button and service recheck a provisional Export Limit plan in a refresh that waits for reconciliation after weather collection. `tests/test_export_limit.py` covers competing refreshes, feedback changes during weather or a planner lock wait, pending and just-completed workers, unavailable feedback, and retained restoration after disabling export control. `tests/test_coordinator.py` verifies unchanged plans still use the fingerprint shortcut with an unused export mapping.
- `tests/test_export_limit.py` verifies that Disable and Disarm supersede an earlier operator request during export preflight. `tests/test_coordinator.py` verifies that a later disarm still wins while startup recovery cancellation or the arming save is pending.
- A newer fresh poll with unchanged settings can corroborate export reconciliation while no command or restoration is unresolved. `tests/test_export_limit.py` exercises unchanged, changed, stale and backward readbacks, pending confirmation and deferred restoration. `tests/test_coordinator.py` verifies that a due HVAC release survives export completion on either side of command-lock acquisition and that a newer planning input still supersedes it.
- Export Limit retry latches gateway replacement or loss of verification when tariff
  evidence also expires or becomes unusable. `tests/test_export_limit.py` covers
  changes during reconciliation, the reservation save and unsent provider rejection.
  It also covers replacement snapshots during pending requests, dry-run evidence
  after a newer replacement readback, and bounded checks during a transport outage
  that makes Home Assistant feedback unavailable. Export tariff and cooldown
  wakeups queue serialized refreshes even while Core is busy.
  The same test module checks target-change attribution across reconciliation,
  planning and preflight, and rejects explicit invalid identity metadata on
  unowned controls. Live-schema fixtures cover partial gateway metadata,
  unrepresentable positive cadence exponents, ambiguous timestamps in declared
  Amber rows, UTC normalization outside the datetime range and inferred ends
  outside that range. The normal input build
  rejects out-of-range starts and declared ends without interrupting unrelated
  forecasts. Registered target changes remain visible when the new HA state is
  missing, unknown or unavailable.
- A future export dispatch in the shared attempt ledger invalidates settled
  reconciliation reuse. `tests/test_export_limit_cooldown.py` verifies that a
  clock correction after remapping reopens the allowance after 24 hours and
  leaves the mapped control's valid cooldown and the original audit intact. A repaired
  cooldown retains the configured interval in effect at repair when the option
  is lowered. Ordinary and guarded dispatch regressions verify that mutable
  rows on a retained Home Assistant State are reparsed before a write.
- The export feedback listener preserves a queued HVAC release across a newer fresh poll with unchanged, settled settings. `tests/test_export_limit.py` delivers the actual listener event during reconciliation and verifies invalidation for changes to settings, stale feedback recovery, backward timestamps, pending commands and restoration.
- Pending export work blocks only export commands and leaves the executor's owned EV safety stop eligible. `tests/test_coordinator.py` covers mixed plans and a disconnected charger with planner ownership. `tests/test_export_limit.py` verifies that an in-flight reconciliation cannot consume a cooldown wakeup or defer the due restore until unrelated telemetry arrives.
- `tests/test_export_limit.py` verifies that an in-place tariff revision blocks Export Limit in both preflight and Armed. The Armed sensor keeps an eligible Enphase profile active. Each Home Assistant State write uses one readiness evaluation for the binary value and its attributes, verified by `tests/test_binary_sensor.py`.
- `tests/test_coordinator.py` verifies that a queued EV start is dropped when the selector changes before or after export completion publishes, including while execution prepares under the command lock. `tests/test_export_limit.py` covers an already-due cooldown follow-up bypassing the normal cadence and retaining priority when telemetry coalesces with it.
- `tests/test_export_limit.py` also covers a cooldown deadline that expires during explicit preflight. The overdue retry waits for the coordinator lock and proceeds even if Home Assistant coalesced the original deadline refresh.
- Synthetic contention comparison: on base `92b4694`, a refresh does not complete while an unrelated transaction holds the command lock; the regression now completes planning before releasing that same blocker. A controlled 80-second command wait plus 3-second reconciliation is separately attributed as 80,000 ms wait and 3,000 ms work. This does not identify the cause of the observed live 81-second event or prove that it is fixed. See `docs/refresh-timing.md`. Full validation remains `scripts/docker-validate.sh` with unchanged statement/branch thresholds.

- Review regressions in `tests/test_refresh_timing.py` verify one requested-counter increment per dispatched reconciliation follow-up, including coalesced triggers, and preserve durable export pauses, outstanding confirmation/restoration and scoped/global pause reasons while reporting reconciliation queueing separately. The generation invalidation still precedes reopening readiness.

## Complete branch coverage gate (6 November 2026)

The previous gate covered every statement but allowed reviewed branch gaps.
The coverage work adds defensive payload, advice lifecycle, coordinator boundary
and adapter restoration regressions in `tests/test_defensive_payloads.py`,
`tests/test_advice_lifecycle_edges.py`, `tests/test_coordinator_boundaries.py` and
`tests/test_adapter_restoration_edges.py`, plus variants in the existing
coordinator/executor suites. Cases include stale/cancelled advice, absent optional
callbacks, configuration handoff, deferred notification failure, command
exceptions with and without manual supersession, zone-only rollback, retained
legacy data and Recorder training failure. Redundant guards after established
runtime/type invariants are simplified without changing their outcomes.

`pyproject.toml` enables branch measurement for ordinary coverage runs.
`scripts/check_coverage.py` rejects any missing statement or branch, including
gaps whose percentage rounds to 100%; `tests/scripts/test_check_coverage.py`
checks both count boundaries and malformed/missing CLI evidence. The branch
baseline is removed. `codecov.yml` requires 100% project and patch coverage; the
existing source attribution and credential-isolated reporting flow is retained.

Verification: `scripts/docker-validate.sh` passed on Home Assistant 2026.10.0
with 5,360 tests passing, five version-specific skips and 36 passing subtests.
The fresh coverage report contains 20,632/20,632 statements and 8,324/8,324
branches (100%, no partial branches) across 88 files. The generated Codecov XML
has line-rate and branch-rate of 1 for every file. A full stable-image run also
passed, followed by the final advice, Codecov path/gate and safety-stop checks.
These are local validation results; hosted Codecov processing requires publishing
the revision and completing its existing CI reporting workflow.

### Completed-zone coast comfort handoff

- `zone_temperature.py::comfort_breached` applies the opposite-boundary exception
  only to canonical aliases returned by `zone_control.py::coast_isolated_rooms`.
  Committed intent, actuator baselines, fresh mapped feedback, exact switch state
  and safe airflow are required. All rooms retain the normal recovery boundary;
  worsening opposite-boundary excursions during coast trigger ordinary handoff.
- `zone_control.py::desired_fields` keeps head-off coast, frozen physical completion
  intent and existing ownership, without changing original restoration baselines.
  `live_rejection` rechecks retained coast immediately before I/O. The economic
  subset gate still selects the existing fallback lifecycle and claims no savings.
- `tests/test_zone_control.py` reproduces the preparation deadline failure in both
  directions, paired aliases, real executor ownership across a reconstructed
  executor/reload, schedule suppression, active-control sensor semantics, period-end
  restoration and repeat release. Negative cases cover closure uncertainty,
  reopening, missing ownership, active intent, sensor/topology/airflow loss,
  participating-room breaches and worsening closed-room excursions.
- Validation remains `scripts/docker-validate.sh`; see `docs/climate-decisions.md`
  for the passive recovery and conservative sensor-noise tradeoff. This is local
  deterministic evidence, not a deployment or a measured HVAC-performance claim.
- Review regressions in `tests/test_zone_control.py::test_review_coast_*` cover
  three-room safe physical airflow after preparation dwell expires, newer room
  readings before/during execution, feedback loss or head restart after final
  confirmation, and stale queued intent after a successful subset change.
  `hvac_adapter.py` supplies the confirmed coast intent to `hvac_control.py`, which
  persists it without replacing original restoration baselines.

### Bounded advisory weather outage continuation

- `weather.py` serializes prefetches and keys the in-memory hourly forecast cache
  by weather source, interval, freshness policy and HA timezone. The fallback
  ceiling is 15 minutes from the last confirmed live fetch before an outage,
  capped by the immutable forecast evidence's configured freshness deadline.
  Healthy identical polls update availability proof without renewing forecast
  age. Outage deadlines survive retries, changed payloads and flapping; only
  successful fetches across five uninterrupted recovery minutes permit a new
  outage window. Restart/reload have no persisted forecast to revive.
- `inputs.py` consumes cached hourly rows even when current conditions are
  unavailable, preserving original unit/coverage metadata and recording zero
  weather confidence. It recomputes age/expiry after prefetch lock waits and
  derives an exact continuous-coverage deadline without extending gaps or tails.
  Failed service requests still assess healthy, fresh legacy attribute forecasts
  using their original issue/update time, including relative array positions;
  invalid or stale evidence stays unavailable.
- `weather_control.py`, `planner_hvac.py` and `climate_runtime.py` constrain both
  climate policies to the existing confirmed lifecycle and last confirmed safe
  intent. `hvac_control.py` stores that intent only after confirmed execution.
  Cached evidence cannot acquire control, reverse/restart, extend a window,
  reopen a zone or increase demand. Forward coast transitions still require the
  PR175 isolation, recovery and airflow evidence.
- `constraints.py`, `executor.py` and `hvac_adapter.py` recheck current ownership,
  live device/room evidence and weather expiry before device writes. The existing
  release transaction restores original settings and schedules. The coordinator
  advances its existing boundary refresh timer to the weather grace deadline.
- `tests/test_weather_outage.py` exercises the observed five-minute outage pattern,
  confirmed isolated Bedrooms, preparation/coast/expiry schedule behavior,
  recovery, non-renewing flaps, unavailable startup, no cache, partial/expired
  coverage, identity changes, restart/reload, concurrent fetches, room/comfort/
  tariff/manual/command failures, demand bounds and no-write live rejection.
  `tests/test_coordinator.py` preserves timeout/cancellation and freshness checks.
  `tests/fixtures/live_schema/weather_outage_provenance.json` supplies supported
  weather response/state shapes and all five issuance aliases with valid, stale
  and malformed values; fixture-backed regressions exercise the actual async
  fetch and unit normalization rather than only the series parser. The long-lived
  identical-poll, legacy fallback and sustained-recovery regressions protect
  the three review findings.
  Full validation remains `scripts/docker-validate.sh`. See
  `docs/climate-decisions.md` for the operator policy and diagnostic semantics.
  Offline evidence is not deployment or physical-performance verification.


## Settings and upgrade compatibility

- The integration exposes everyday equipment and policy settings separately from advanced tuning. The OptionsFlow projects existing configuration into the PV, vehicle, room, priority and price editors. Tests exercise form serialization, upgrade handling and persisted edits.
- Opportunistic EV charging and priority edits replan in place and retain unrelated ownership. Deterministic preconditioning timing changes preserve scheduled AI authority and climate learning that matches the installation's configuration. See `tests/test_coordinator.py` and `tests/test_climate_engine.py`.
- Room changes retain saved safety limits and verified layouts. Replacing room hardware requires a newly verified layout and checks for actuator conflicts. Changing paired actuators or verified safe-open sets revalidates the physical layout. Switching room control mode refreshes HVAC policy without disarming unrelated controls. Changes to the native dedicated vehicle deadline replan in place. For a legacy helper, the effective deadline follows the helper's reported value. Charger limits remapped to amps require explicit voltage and phase confirmation. Enphase profile acquisition requires distinct configured roles. Profile writes and confirmation use the current Select options, including changes made while Planner saves the original profile. Coverage lives in `tests/test_config_flow.py`, `tests/test_conditional_ev_options_runtime.py`, `tests/test_coordinator.py`, `tests/test_discovery.py` and `tests/test_enphase_adapter.py`.
- The charging strategy editor reads the legacy EV strategy without changing the existing safety fingerprint. Version 5.3 of the config entry retires the saved AI Task service string and safety bypass. The normal upgrade leaves device mappings, custom planner values, ownership records and automation interfaces available. Entries with the bypass enabled return to Review and require normal preflight. See `tests/test_upgrade_runtime.py` and `tests/test_conditional_ev_options_runtime.py`.

### Estimated HVAC power in AI mode

`ai_projection.py` evaluates local tariff preparation after AI admission and
checks the combined projection. `ai_ownership.py` persists the load and end
time and rechecks eligibility. `executor.py` excludes estimated power from
meter deductions. Tests in `tests/test_ai_schedule.py` cover negative export
prices, early release, overrides and grid constraints. The live load guard
is exercised in `tests/test_control_runtime.py`.

### Mixed-zone tariff preparation

`executor.py` freezes the running subset before saving ownership.
`hvac_adapter.py` checks zone modes through confirmation and restores only
acquired targets. See mixed-zone regressions in `tests/test_control_runtime.py`
and `tests/test_hvac_restoration_baseline.py`. `tests/test_ai_schedule.py`
verifies the anonymous limits in `ai_schedule.py` using `climate_inputs.py`
without room mappings. Both Shared and synchronized modes are covered,
including inspection of persisted snapshots before dispatch.
Paired-room completion and loss of airflow proof are checked by `test_estimated_climate_rechecks_owned_window`.

### Running Daikin with paired rooms

The executor calls `async_prepare_paired_zones` before ownership persistence.
`hvac_adapter.py` uses verified same-mode AirBase memory for requested
openings, confirms the shared head and airflow, and checks active thermostat
bounds before zone writes. `tests/test_daikin_memory.py` covers AI and
deterministic dispatch with delayed feedback, unavailable memory, stale
limits, cancellation, airflow transfer, controller replacement and restore.
The paired-room cases cover both estimated-power local preparation and a
measured-power AI request with synthetic room trajectories and real comfort,
recovery and savings validation. They include
cancellation before opening a room, a changed thermostat step during restore,
and rejection when a head change could alter an idle room's saved target.
A deferred paired room can rejoin after the pause and hysteresis checks
when its original, independently read mode target still matches and its
switch remains owned. Tests also interrupt the final controller read to
verify that a paused guard, a cleared flag or an expired lease prevents dispatch.
The synthetic AirBase replay in `tests/fixtures/hvac/airbase_running_zone_memory.json`
exercises retained values after a head change. The running-zone tests also cover
late native head feedback, contradictory active feedback before persistence,
and explicit AI cooling alongside estimated-power local preparation.

### AI tariff boundaries and room limits

`climate_inputs.py` captures the import interval. `planner_hvac.py` checks it
at local acquisition and caps dispatch at its exclusive end. `executor.py`
checks live pricing and shared-room startup margins before each takeover write.
The automation-pause tests in `tests/test_ai_execution_edges.py` verify rollback
on expiry, missing feedback and changed room demand. For an owned run, `ai_ownership.py`
checks the successor price during a delayed update and rechecks the existing
window without extending its deadline.
`zone_control.py` checks tighter comfort bands and installer airflow.
`coordinator.py` permits local revalidation of an export-only hold when the
gateway is uncapped and every block allows it. Expiry and joint validation
still apply. `ai_schedule.py`, `ai_projection.py`, `storage.py` and
`diagnostics.py` distinguish provider decisions from local preparation.
See the tariff, shared-room, paired-room, export-hold and rationale tests in
`tests/test_ai_schedule.py`. The Amber interval fixture and the adapter tests in `tests/test_daikin_memory.py` cover delayed updates and closed-room protection. These are simulated checks.

The deadline callback in `coordinator.py` uses `async_finish_ends` in
`ai_ownership.py` to close due windows only. Fresh planning passes check
all owned windows. Tests in `tests/test_coordinator.py` and
`tests/test_ai_schedule.py` exercise simultaneous export and climate windows.
`tests/test_ai_execution_edges.py` checks rollback across a price boundary.
`tests/test_diagnostics.py` checks execution attribution.

### Repository checks

Tests combines reusable metadata/HACS, hassfest, spelling and quality workflows
with applicable Docker and package jobs. Isolated locale changes exercise their
consumers. A manifest version-only diff may include the changelog and still
requires packaging. Mixed implementation changes retain full validation.
See tests/scripts/test_select_ci_checks.py and tests/scripts/test_repository_checks.py.

Shutdown resource checks in tests/test_shutdown_resources.py complement the existing in-flight execution tests. See docs/validation-warnings.md for CI evidence.

## EV startup power feedback

`ev_adapter.py` timestamps the first actual start dispatch. `executor.py` limits
the exception to the missing power issue in the owned stop decision, including
its confidence penalty. `coordinator.py` schedules the earlier of the five-minute
cutoff and the existing allocation deadline under the command lock.
The startup_meter tests in `tests/test_executor.py` and `tests/test_coordinator.py`
exercise dispatch, expiry without a state change, recovery, stale timers,
restart and independent safety failures with simulated Home Assistant states.

## Enphase session current confirmation

- `enphase_charger.py` resolves the independent session current by device,
  config entry and unique ID. `ev_adapter.py` bounds pending writes, verifies
  the live session and compensates failed adjustments.
- `executor.py` reserves startup capacity and checks continuing draw.
  `coordinator.py` watches session changes. `ev_modes.py` preserves charging
  intent through a bounded startup meter gap.
- `tests/test_enphase_session.py` uses a sanitized timing and power fixture.
  The observed manual change was to 16 A. Automatic correction to 18 A is a
  simulated scenario. `tests/test_control_runtime.py` and
  `tests/test_enphase_dispatch.py` cover stale input and takeover safety.
- Green dispatch still invalidates the general plan on room temperature and session feedback. Only valid, dedicated temperature reports and matching Enphase current acknowledgements count toward the pending Green write. The runtime tests also inject conflicting readbacks, user intervention, changed bounds, stale power and unplugging.
- A Green adjustment queued during startup must respect a current hold confirmed before dispatch. A stop remains eligible throughout the hold.
- A default-only Enphase receipt can retain an unchanged prior session reading only while both charging indications are off and the meter is fresh at zero. It cannot confirm a running session or release capacity.

Green starts with Enphase session current and update status require a further 90 seconds of forecast cover for default-current confirmation. Verified full-battery solar export caps each interval of the entire immediate local start window, including confirmation. Meter freshness, signed allocations, minimum hold and five-minute feedback deadlines are unchanged. A pending update blocks acquisition. Settlement triggers fresh planning. A missing startup sensor alone cannot supersede a confirmed Manual baseline. Live confirmation remains mandatory.

The 7 A to 17 A replay in `tests/test_control_runtime.py::test_idle_start_meter_refresh` checks an export refresh before or during dispatch and an export-only recovery timer during an idle Green write. Export-dependent plans, mixed recovery and tariff changes still roll back before switch-on.

An exact Green current acknowledgement advances the plan generation immediately. The coordinator schedules its follow-up refresh after adapter evaluation so an unrelated pending export area cannot recursively start export reconciliation during that receipt. Any additional invalidating event still vetoes dispatch. See test_idle_start_meter_refresh for the 20 A to 14 A default change, idle 32 A session and concurrent draw cases.

The 6 A startup race is covered by test_green_wait_queued_during_meter_confirmation. A queued economic wait cannot cancel a newer confirmed hold. Safety stops, target completion, missing export evidence, current mismatch, expired leases, provider decisions and later plans are preserved.

Green charging window evidence is covered by test_green_evening_load_peak_explains_wait in tests/test_ev_modes.py. A later household demand peak still prevents an underpowered start.

Manual Green current changes and unchanged session renewals are covered by test_manual_session_limit and test_running_session_reservation in tests/test_enphase_session.py, including loss of charging feedback before dispatch.

Shared morning solar allocation is covered by test_shared_morning_start in tests/test_ev_modes.py. The replay checks the 6 A start and rejects insufficient live or conservative forecast power, price conflicts, competing loads and unverified site conditions.
