# Entity state publication performance

This change selects reconciled calendar records before constructing returned
Home Assistant `CalendarEvent` objects. State publication selects the current or
next record; range queries select records overlapping the requested range.
Current-plan windows are still expanded into events before reconciliation and
filtering, so those objects are additional work. Confirmed history within the
365-day/1,000-record retention ceiling participates in validation and reconciliation
before selection, including archived UID suppression and running-window matching.
The ceiling also applies when loading legacy Store data. Descriptions,
confirmation rules and control execution are unchanged.
Each Home Assistant calendar state write reconciles the event once, including
when there is no upcoming event. State, attributes and transition alarms share
that result until the write returns or raises. Each subsequent write, direct
property read outside a write and range query uses fresh inputs.

## Reproduction and measurements

Measurement base: `50fc72b7fbcd8b37aa91e149df39cc3e18547f3d`, including PR #167
(refresh timing/lock contention) and PR #169 (development tooling). These entity
property reads are separate from coordinator refresh timing.

The measurements below used HA 2026.10.0 and Python 3.14. To repeat the
benchmark on the current pinned Home Assistant image, run

```sh
scripts/docker-pytest-fast.sh -s tests/test_entity_publication.py
```

The direct getter benchmark and the state-write regression are separate.
The latter calls `async_write_ha_state()` with control enabled, disabled and
re-enabled and checks one reconciliation per write alongside state and alarms.

The fixture uses 5,000 synthetic confirmed historical actions, one current action
and nested Unicode evidence. It contains no household history. The calendar test
executes HA's actual `state`, `state_attributes`, and `event` getters, matching
its state/attributes/alarm-selection sequence. cProfile locates the expensive
calls. No assertion depends on elapsed time.

| Same synthetic publication sequence | Main | Local change |
| --- | ---: | ---: |
| HA calendar event constructions | 15,006 | 6 |
| Profiled duration | 877.145 ms | 156.943 ms |
| Calendar record normalization calls | 9 | 9 |

These are individual local measurements, including profiler/mock overhead, not a
latency distribution or performance guarantee. Other profiled runs ranged from
733 to 877 ms before and 157 to 186 ms after. One unprofiled fixed sequence took
51.683 ms. The baseline fails the deterministic `event_constructions == 6`
assertion; the fixed version passes. A single-event historical range constructs
only two objects (the current plan event and the matching historical event),
and a full historical query returned all 5,000 confirmations at that measurement
base. Current retention bounds that query to the newest 1,000 confirmations within
365 days; these original timings are not measurements of the retention change.

The same fixture exercises the actual Next actions sensor value and attributes
three times. It took 5.171 ms total, retained 9,711 UTF-8 JSON bytes, marked
`attributes_truncated`, and preserved source data. This initial scalar fixture
did not establish a slow path. A subsequent fuller fixture below identified repeated conversion and AI-matching work. The existing
Recorder byte budget and full diagnostic sources are retained.

Regressions cover repeated reads, exact end-time rollover, expiry, replans,
options, physical feedback and ownership changes without replanning, a backward
clock change, historical range queries, archived UID suppression, offset-aware
ordering, nested attribute compaction and source nonmutation.

## Fuller Next actions profiling

`tests/test_next_actions_publication.py` adds three actions (EV scheduling,
climate preparation and Export Limit), 192 EV allocation slots, 48 export tariff
blocks, eight zones, nested load-model validation and cleaning evidence, weather
diagnostics and disabled/pending/accepted AI cases. The fixture executes actual
capability discovery with deterministic state, service and registry fakes.

The initial implementation walks attributes once with `to_jsonable`, then again
to normalize them. A single normalization walk now converts Store types as
needed. Datetime, enum, dataclass, tuple/set and fallback representations remain
compatible. Compaction profile selection and resulting attributes match the
prior conversion pipeline exactly; source data remains untouched. AI advice
matching now computes the safe current plan's fingerprint once for the current
read and shares it with pending matching. No fingerprint or presentation data
is cached across reads; provider and plan safety checks remain on every read.

| Three complete reads, profiled | Before | After |
| --- | ---: | ---: |
| AI disabled duration | 40.448 ms | 35.955 ms |
| AI pending duration | 59.393 ms | 44.555 ms |
| AI accepted duration | 55.486 ms | 45.192 ms |
| Redundant whole-attribute conversion walks | 3 | 0 |
| Plan hashes when advice is pending | 6 | 3 |

Total Python function calls fell from 234,486 to 172,992 with AI disabled and
from 361,449 to 236,538 with AI pending. These are individual synthetic runs,
including profiler/mock overhead. Assertions constrain operation counts and
exact payload compatibility, never elapsed time. Both the conversion and hash
bounds fail against the prior implementation. Final JSON sizes remain exactly
9,037 / 9,045 / 9,200 bytes respectively, including the same truncation marker.
These improvements still do not reproduce or explain a 0.706-second live write.

Additional regressions change an action in place without a new plan ID, update
pending advice, weather-cache age, live capability evidence, options, ownership
and provider configuration without a coordinator replan. They prevent stale
presentation while preserving the current Recorder byte budget and safety gates.

## Limits and live evidence

Read-only evidence collected on 6 November 2026 identified HA 2026.11.0 warnings
for the calendar (0.645 seconds) and Next actions (0.706 seconds). Installed
version 1.4.10 does not identify its source commit. The grouped log does not
independently map each warning to each first/latest timestamp. Refresh-duration
Recorder samples measure coordinator work, not these entity writes.

This synthetic reproduction demonstrates avoidable calendar work; it does not
establish the cause of either live warning or prove live improvement. Calendar
history reconciliation still scales with retained history, and a deliberately
wide historical query still constructs every matching event. Current-plan
expansion still constructs each planned window before filtering: a synthetic
fragmented EV schedule with 576 slots constructs 288 plan-window objects and one
returned event for a single `event` read. Moving or caching that work would
require further measured evidence and careful invalidation;
this patch avoids that broader change. Host contention and other event-loop
work remain possible contributors to the live warnings. The live Next actions
warning remains unexplained by these fixtures; a bounded shape/count/byte-size
fixture from the warning period would be needed to distinguish a large
intermediate payload from host contention. No live instrumentation or deployment
is part of this change.

## Validation

- `scripts/docker-validate.sh`: passed on the pinned HA 2026.10.0 baseline,
  including lint, strict mypy, quality-scale evidence, full tests, coverage,
  replay/schema/history fixtures, HA configuration, runtime compatibility and
  package smoke. Full suite: 5,281 passed, 5 skipped, 36 subtests passed;
  20,638/20,638 statements covered (100%), branch regression gate passed.
- Focused tests on HA 2026.11.0: 226 passed. Files:
  `tests/test_entity_publication.py`, `tests/test_next_actions_publication.py`,
  `tests/test_calendar.py`, `tests/test_calendar_history.py`, `tests/test_sensor.py`,
  `tests/test_entity.py`, `tests/test_binary_sensor.py`.
- `git apply --check` on a clean snapshot of the base: passed.
- Review-time comparisons against the unchanged base matched all 1,500
  mixed-type/deep/compacted normalization cases, 1,200 calendar current-event and
  range pairs, 20 physical-feedback event selections, and 24 AI matching
  provider/plan/safety variants. The fragmented current-plan probe above limits
  the construction claim to the reconciled-record stage.

The focused runs used isolated Docker containers with pinned test dependencies,
`python3 -m pytest -q -s tests/test_entity_publication.py` for the reproduction,
and `python3 -m pytest -q` with the seven files above for compatibility.
Local development and validation performed no release, deployment, live API call
or production instrumentation.

## Decision Summary thermal diagnostics

Decision Summary attributes include climate learning evidence. Within one read,
the thermal summary filters each source and mode's windows once, then shares the
result between retained counts, qualification and current-mode readiness. Shared
unit load aggregation reuses each parsed timestamp when deduplicating samples.
Each read evaluates expiry against the current clock.

On Home Assistant 2026.11.0, the synthetic regression in
`tests/test_sensor.py::test_decision_summary_reads_thermal_history_once` exercised
eight sources with 96 windows per mode and 17,280 climate observations. Timestamp
reads fell from 13,080 to 3,096. Individual unprofiled attribute reads took
7.377 ms before and 2.863 ms after. The test asserts work counts and published
values, including expiry. These measurements do not reproduce the reported
756 ms warning or establish its cause on the live host.

## Recorder history for planner status sensors

The sensors below publish the same live state and bounded attributes for
dashboards and templates. Home Assistant Recorder stores their state values,
standard sensor metadata, and these planner attributes for new history rows.

| Sensor | Planner attributes retained in history |
| --- | --- |
| Current state | Mode and health |
| Next actions | Mode, health, and action count |
| Decision summary | Planned and rejected action counts |
| Plan health | Plan status, mode, input health, issue count, and bounded issue details |
| Planning duration | Duration is the state value in milliseconds |
| Recovery | Reason, stage, source identity, and recovery milestones. Sample readings and ages are live. |
| EV charging status | Charging and recovery evidence, including the Charge now deadline. The fallback countdown is live. |
| Current load forecast | Expected and conservative power, model status, and fallback evidence. Plan snapshot fields, ages, and the recent correction factor are live. |

Refresh timestamps, plan IDs, detailed action and forecast snapshots, and
refresh telemetry remain available on the live entities. Historical views
have the smaller set of attributes after upgrade. The Plan calendar reads its
own stored history, and forecast learning and EV charge calibration continue
reading the configured input entities from Recorder.

Existing Recorder rows follow Home Assistant's configured retention. To reclaim
disk space sooner, operators can purge history for specific planner entities
and let Recorder repack the database. A targeted purge removes matching
state history older than the chosen retention period.

`tests/test_next_actions_publication.py` exercises platform-created sensors
through Home Assistant's state writer and Recorder's serializer. It verifies
that changing plan IDs and timestamps leaves the recorded attributes identical,
live attributes still update, and health transitions, issue details, duration
values, recovery, charging, and forecast changes remain available in history.

### Storage comparison across planner entities

The original replay ran in Home Assistant 2026.12.0 and recorded 240 synthetic one-minute
refreshes for the 27 entities available before the battery export switch. It covered a 30-refresh load outage,
charging and ownership transitions, an optional vehicle profile, and changes in
the recent correction factor with stable rounded forecast values. The reference
profile applies the original five filters from `c672e2a`. Both profiles run the
same fixture in separate temporary databases.

```sh
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/work:/work/tests \
  -v "$PWD:/work:ro" -w /work ghcr.io/home-assistant/home-assistant:2026.12.0 \
  sh -c 'sh scripts/install-test-dependencies.sh && python3 scripts/benchmark_recorder_storage.py'
```

Bytes are the sum of the JSON lengths of the distinct attribute blobs for each
entity. SQLite state rows, indexes, and free space add to the database size.

| Entity | State rows | Distinct attribute blobs before → after | Attribute bytes before → after |
| --- | ---: | ---: | ---: |
| Recovery | 240 | 240 → 2 | 205,710 → 1,378 |
| Current load forecast | 240 | 240 → 2 | 153,530 → 929 |
| EV charging status | 33 | 32 → 3 | 10,311 → 755 |
| Current state | 240 | 1 → 1 | 44 → 44 |
| Next actions | 240 | 1 → 1 | 61 → 61 |
| Decision summary | 240 | 1 → 1 | 52 → 52 |
| Plan health | 240 | 1 → 1 | 124 → 124 |
| Planning duration | 240 | 1 → 1 | 54 → 54 |
| Armed | 1 | 1 → 1 | 870 → 870 |
| Climate control active | 3 | 2 → 2 | 145 → 145 |
| Plan calendar | 3 | 3 → 3 | 461 → 461 |
| EV vehicle selector | 2 | 1 → 1 | 84 → 84 |
| Active EV vehicle | 1 | 1 → 1 | 56 → 56 |
| Load forecast coverage score | 1 | 1 → 1 | 297 → 297 |
| Mode | 1 | 1 → 1 | 23 → 23 |
| Each of the five switches and seven buttons | 1 | 1 → 1 | 2 → 2 |

The three additional filters reduced their combined attribute JSON from 369,551
to 3,062 bytes. The replay verifies that the recorded sequence of state values
matches for every entity. This comparison uses synthetic data in disposable databases.
Live disk usage depends on the installation's refresh patterns and retention.
