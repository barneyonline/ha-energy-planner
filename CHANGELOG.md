# Changelog

## Unreleased

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep Green Charge available when Enphase mode feedback arrives after Home Assistant starts and vehicle identification is still pending.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 2.0.3 - 2027-01-02

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Shared charging can now start while a partially charged home battery absorbs solar. Planner targets half the smaller of measured and expected surplus, and still requires enough solar under a conservative forecast after accounting for competing loads. This allowance applies only at startup. ([#281](https://github.com/barneyonline/ha-energy-planner/pull/281))
- Green charging can now start through an export status refresh when the plan is independent of export control. Tariff changes and other unexpected input changes still cancel the start. ([#281](https://github.com/barneyonline/ha-energy-planner/pull/281))

### 🔧 Improvements

- Planner reuses household load estimates for identical intervals across the standard and extended EV forecasts. It recalculates partial intervals when their duration changes and checks forecast coverage separately for each horizon. ([#280](https://github.com/barneyonline/ha-energy-planner/pull/280))

### 🔄 Other changes

- Merge coverage tests now keep generated Python bytecode out of the integration directory. ([#281](https://github.com/barneyonline/ha-energy-planner/pull/281))

## 2.0.2 - 2027-01-01

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Green charge now lowers a valid charger setting above the planned rate to match the rate and available solar. If the minimum current, a hold or the daily adjustment limit prevents a safe reduction, Planner pauses charging. The higher setting alone no longer triggers a setup alert. ([#277](https://github.com/barneyonline/ha-energy-planner/pull/277))
- After a confirmed EV start from idle, Planner can wait up to five minutes for temporarily missing power readings. It keeps capacity reserved, blocks new automatic power commands and requests a stop if feedback does not recover. Restarting Planner cannot extend the wait. ([#278](https://github.com/barneyonline/ha-energy-planner/pull/278))
- Enphase chargers can start at their default current even when the slider shows a lower value. With amp control mapped, Planner reserves the physical maximum for startup, checks actual draw and allows one downward correction. If it cannot verify the correction, it requests a stop. ([#278](https://github.com/barneyonline/ha-energy-planner/pull/278))
- Fixed Green charge sessions pausing because a solar forecast decision predated confirmation of the charging current. Planner rechecks the decision and verifies manual current changes against the slider, session current, meter and available capacity before renewing at the confirmed limit. ([#278](https://github.com/barneyonline/ha-energy-planner/pull/278))
- On Home Assistant 2027.1 and later, diagnostics exports redact repair reasons that can reveal battery schedule times. Full details remain visible in Repairs. ([#275](https://github.com/barneyonline/ha-energy-planner/pull/275))
- Fixed handling of storage write and serialization failures on Home Assistant 2027.1 so Planner blocks commands when it cannot save state and can retry safely. ([#276](https://github.com/barneyonline/ha-energy-planner/pull/276))

### 🔧 Improvements

- Green charge now identifies the interval with the least available power when explaining a wait. For an immediate start with a full battery, verified export caps the solar forecast during startup. Later intervals still need sufficient forecast surplus. ([#278](https://github.com/barneyonline/ha-energy-planner/pull/278))
- Documented the Home Assistant 2027.1 requirement to enable the Planner entry and complete migration before editing EV settings or vehicle profiles. ([#276](https://github.com/barneyonline/ha-energy-planner/pull/276))

### 🔄 Other changes

- Expanded regression tests and Enphase session fixtures, added vehicle options to runtime compatibility checks and updated smoke test reporting for a known ACME warning. Applied the pinned Ruff formatter.

## 2.0.1 - 2026-12-30

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Fixed unnecessary heating and cooling before peak tariffs in all preconditioning modes. With mapped room sensors, Planner now requires a room outside its comfort range or a recent indoor trend that predicts a breach by peak start. The outdoor forecast must support that prediction. A repeated current reading cannot substitute for a forecast.
- Without mapped room temperatures, a thermostat within its comfort range requires both current and forecast outdoor temperatures beyond the same limit and room to move towards the target. Planner ignores thermostat readings in non-Celsius systems.
- Fixed economic plans that could start preconditioning based on standby power alone, even at negative prices. New and renewed plans must predict active heating or cooling during the period when the system would coast, supported by historical operation in that mode.
- Planner now discards queued climate plans when mapped room temperatures or comfort limits change, even slightly, and checks demand again before taking control.

### 🔧 Improvements

- Clarified the preconditioning settings and [climate decision guide](docs/climate-decisions.md). Cooling only still requires cooling demand. The lower cooling target determines when to stop.

### 🔄 Other changes

- Expanded regression tests and updated the Home Assistant smoke test to distinguish current weather from the peak forecast. Applied the pinned Ruff formatter in [#273](https://github.com/barneyonline/ha-energy-planner/pull/273).

## 2.0.0 - 2026-12-27

### 🚧 Breaking changes

- The shared planning horizon now defaults to 24 hours. Saved 12-hour values
  migrate to 24. Existing automatic discharge opt-ins carry over and may now
  allow Planner to suspend all three Enphase schedule families and temporarily
  edit an existing schedule. Weekly records can recur after failed cleanup.
  Review permissions before upgrading. If cleanup fails, check the
  Enphase app for temporary windows and suspended schedules before the
  same weekday returns.

### ✨ New features

- [Battery optimisation](docs/battery-optimisation.md) compares grid charging,
  preservation, self-consumption and export. Adds an Import Control switch,
  Battery Optimisation and Forecast Benefit sensors, and separate permissions for weekly Enphase schedules. With
  compatible Energy Manager actions, Planner verifies new schedules by
  ownership, can reuse a single disabled schedule and explains blockers by
  operation. It accounts for delayed readings and reduced power when
  checking delivery and updating forecasts. Grid charging can enable Enphase
  grid charging and record acknowledgement of its disclaimer.
- You can reserve a percentage of the grid import limit for other loads and
  set how old the latest consumption sample can be during load recovery.

### 🐛 Bug fixes

- If Enphase returns no schedule ID, Planner can now withdraw the temporary
  schedule once a refresh confirms that it owns the only new schedule.
- Planner now gives short-interval meters up to one minute to report the
  final energy reading when it has a matching battery reading from the
  end of the scheduled window.
- When a tariff forecast omits interval lengths, repeated timestamps now
  form one boundary. Planning and climate decisions use the last valid
  price for that instant, even across different UTC offsets.
- Household load forecasts can recover when the first cached day is incomplete
  or recent validation data is sparse. Planner can use nine complete days
  or draw on up to 14 days of cached history to reach 144 comparisons.
  Both recent validation days must contribute and accuracy checks still apply.

### 🔧 Improvements

- Battery decisions now account for backup reserve, shutdown level, device
  power limits and schedule locks. With Profile Control permission, Planner
  can switch to Self-Consumption and recheck access before scheduling.

### 🔄 Other changes

- Release packaging now uses the integration manifest version independently of `pyproject.toml`.
- Updated contributor and release guidance. CI now checks changed files,
  tests the minimum supported Home Assistant version, verifies coverage
  uploads and records import and shutdown diagnostics.
- Improved issue labelling and pull request assignment recovery. Updated
  the checkout, Python setup and Codecov actions.

## 1.9.10 - 2026-12-27

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Household load forecasts can now recover after outages by using up to four extra days of locally cached history when the usual 10-day window has less than 80% usable data. The same coverage and accuracy checks still apply.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.9.9 - 2026-12-26

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Energy Planner now keeps the existing safe-state restore alert when startup retries report the same failure.

### 🔧 Improvements

- Household load forecasts now train on the last 10 completed local days and can reuse locally saved 15-minute averages when Home Assistant purges older history.
- Battery planning now reuses matching forecast calculations and combines duplicate discharge cancellation requests.

### 🔄 Other changes

- None

## 1.9.8 - 2026-12-24

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Automatic EV charging now keeps the requested current limit when the idle charger reports 0 W during startup.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.9.7 - 2026-12-23

### 🚧 Breaking changes

- None

### ✨ New features

- Add a default-off [battery discharge executor](docs/battery-discharge.md). Starts stay blocked without verified native one-shot protection.
- Set the regular Planner update interval independently of household planning slots.
- Evaluate battery export recommendations on Amber’s five-minute trading clock, including partial intervals.
- Compare Enphase battery export opportunities with retaining energy for future demand. The optional [battery export recommendations](docs/battery-export.md) stay advisory because weekday schedules can repeat.

### 🐛 Bug fixes

- If Home Assistant shuts down during climate schedule restoration, Planner retries after restart. Schedules that were already off stay off.
- Reduce slow Plan calendar updates by reconciling history once per Home Assistant state write.
- Suppress stale EV power warnings while fresh charger feedback confirms
  the vehicle is unplugged and charging is inactive. Power controls still
  require fresh readings.

### 🔧 Improvements

- Availability warnings identify the affected sensor, control, comfort helper or forecast source.
- Speed up climate model validation by reusing daily history and skip redundant work during Planner updates.

### 🔄 Other changes

- Restore automatic pull request assignment.

## 1.9.6 - 2026-12-18

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Green charge now keeps the requested current reserved when the meter still reports 0 W while Enphase confirms startup. This prevents the planner from rolling back the start prematurely.

### 🔧 Improvements

- When the home battery is full, Green charge can use verified solar export to support the forecast during the initial hold. The planner excludes battery discharge from that estimate.

### 🔄 Other changes

- None

## 1.9.5 - 2026-12-18

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Green charge can now use forecast solar when a confirmed zero export limit curtails production. It also reserves power for the home battery when it is still charging at a reported 100%.
- Green charge reduces current or stops after the hold if grid imports or battery discharge persist. A continuing shortfall prevents an immediate restart.
- Planner keeps a confirmed zero export limit it set during automatic recovery when the tariff still calls for it.

### 🔧 Improvements

- Green charge now waits up to 90 seconds by default for pending Enphase feedback after a single start request.

### 🔄 Other changes

- None

## 1.9.4 - 2026-12-18

### 🚧 Breaking changes

- None

### ✨ New features

- Choose Automatic, Green charge, Charge now or Off for each vehicle on an Enphase EV charger. Green charge sets whole amps from forecast solar surplus, holds the current for at least 30 minutes and supports AI scheduling. See [EV charging decisions](docs/ev-scheduling.md).

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.9.3 - 2026-12-14

### 🚧 Breaking changes

- None

### ✨ New features

- Auto can identify a vehicle that missed a brief unplug once charging resumes. Configure the optional **Vehicle charging power sensor** for each car. Recovery requires fresh, timestamped power from one matching car and no conflicting evidence.

### 🐛 Bug fixes

- In AI mode, wait for a current import interval before local tariff preparation and identify locally added climate actions in diagnostics.
- Protect tighter room limits during estimated-power preparation and recheck unchanged export settings locally when all feed-in windows allow unrestricted export.
- Fresh meter readings can keep a validated AI schedule active until its original deadline. Mode, Armed and Recovery skip duplicate status reports.

### 🔧 Improvements

- Set the AI update interval in Decision source from 1 to 240 minutes (default 15). Sensor changes and Replan still check safety locally. They no longer trigger early AI requests. A rejected or expired schedule must wait for the next scheduled request.
- The Recovery sensor retains the latest AI schedule wait and its timing after automatic control resumes.

### 🔄 Other changes

- None

## 1.9.2 - 2026-12-13

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent unnecessary switches from Active to Recovering in AI mode after routine changes in solar radiation, humidity, room temperature, weather or battery and EV charge levels. Energy Planner keeps the existing schedule only if it passes local safety checks, with its original expiry.

### 🔧 Improvements

- None

### 🔄 Other changes

- Removed AirBase start-from-Off guidance from the README. AirBase behaviour is unchanged.

## 1.9.1 - 2026-12-13

### 🚧 Breaking changes

- Energy Planner now requires Home Assistant 2026.12.0 or newer. Upgrade Home Assistant first.

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent unnecessary switches from Active to Recovering in AI mode when Daikin readings change or measurements arrive during a schedule refresh.
- Fixed Daikin preconditioning when a running system needs another paired room. Both scheduling modes now verify the saved room target, wait for head and room feedback, and restore the original airflow on release.
- Recognise an active AI charging window when a refreshed plan omits a redundant EV start. Count synchronised EV load increases once when checking available grid capacity.
- Export diagnostics with JSON-compatible timestamps.
- Ignore oversized numeric readings and keep the original forecast when a stored calibration factor overflows.

### 🔧 Improvements

- Offer a single export window across two adjacent nonnegative feed-in periods, with both tariffs checked before dispatch.
- Include recent AI decision changes and execution results in diagnostics.

### 🔄 Other changes

- None

## 1.9.0 - 2026-12-12

### 🚧 Breaking changes

- None

### ✨ New features

- AI climate planning now compares deeper and shallower preconditioning before a price rise and reports how close rooms came to their targets on the previous observed run.
- AI schedules now consider live power, forecast accuracy, learned climate behaviour and recent decisions. The planner explains how to compare import costs and export credits. Optional net grid and battery power sensors can be mapped under Energy.
- Use **Force Active** under **Configuration** to turn on Automatic control and temporarily relax forecast, confidence, history and timing requirements. Manual overrides, equipment limits and required input checks still apply. **Recovery** shows pending areas, missing inputs and temporary overrides.

### 🐛 Bug fixes

- Keep closed Daikin zones off during tariff preconditioning and restore only the settings Energy Planner took over.
- Keep separate pauses for each control area across failures, restarts and partial resumes. Allow owned climate settings to be restored while new control is pending.
- Recheck EV charging at tariff and allocation boundaries. Prefer feasible normal-price runs, stop unauthorised premium charging and retain spending when the meter contradicts delivery.
- Preserve Enphase recovery information after uncertain commands, respect intervening selections and exclude unsent requests from command allowances.
- Retire disabled or missed climate schedules, enforce phase and weather expiry, and remove discarded HVAC demand from the plan.
- Honour declared energy forecast intervals and missing readings. Apply export caps and partial cooldowns to cost and profile decisions, and show the first upcoming export change.

### 🔧 Improvements

- Reuse climate history lookups across AI simulations to reduce repeated work when comparing forecasts.
- Automatic control resumes eligible areas on the first safe plan and accepts a single fresh household load reading.
- A temporary AI provider outage preserves a matching published schedule until its original expiry.

### 🔄 Other changes

- Fixed the development helper on macOS Bash 3.2 when no optional Docker flags are needed.

## 1.8.3 - 2026-12-12

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Recognize Home Assistant's built-in unit attribute on Amber import and export tariffs so AI scheduling can resume and Automatic control can re-arm after its safety checks.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.8.2 - 2026-12-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Resume AI scheduling after the Enphase Export Limit cooldown when native tariff data is valid and an attribute exceeds the refresh cache limits. Automatic control re-arms after the usual safety checks.
- Reject AI replies when a tariff price, unit, or forecast issue time changes during planning. Keep Automatic control disarmed when Planner cannot verify a provider value used for tariff evidence.

### 🔧 Improvements

- Show the tariff entity, field, native type, and reason in **Next actions** and integration diagnostics when the refresh fingerprint cannot be built.

### 🔄 Other changes

- None

## 1.8.1 - 2026-12-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Resume AI scheduling after startup when nested export tariff data previously kept Energy Planner in Recovery after the cooldown. Automatic control still requires a valid schedule and the usual safety checks. ([#215](https://github.com/barneyonline/ha-energy-planner/pull/215))
- Keep valid export tariff rows usable when an unused forecast has an invalid issue timestamp. Export control stays blocked when the tariff it needs has an invalid issue timestamp. ([#215](https://github.com/barneyonline/ha-energy-planner/pull/215))

### 🔧 Improvements

- Show why an AI schedule request could not start in **Next actions**, including unavailable inputs, an expired forecast window, or disabled AI scheduling. ([#215](https://github.com/barneyonline/ha-energy-planner/pull/215))

### 🔄 Other changes

- None

## 1.8.0 - 2026-12-11

### 🚧 Breaking changes

- Removed the safety bypass. Upgrades that used it return to Review and require ordinary preflight before Automatic control can resume. ([#213](https://github.com/barneyonline/ha-energy-planner/pull/213))

### ✨ New features

- Added an opt-in AI decision source that proposes a joint EV, climate and Enphase schedule through Home Assistant AI Task. Energy Planner validates each schedule locally before it can control equipment. ([#212](https://github.com/barneyonline/ha-energy-planner/pull/212), [AI decision mode](https://github.com/barneyonline/ha-energy-planner/blob/6ccfff9660ac5bafd1d96c59030b03a2fbde036b/docs/ai-decision-mode.md))

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Simplified Energy Planner settings with dedicated vehicle, climate room and advanced settings editors. ([#213](https://github.com/barneyonline/ha-energy-planner/pull/213))
- Combined the PV forecast source selection and made EV price limits optional values. Existing mappings, custom tuning, vehicle IDs, and automation actions carry forward. ([#213](https://github.com/barneyonline/ha-energy-planner/pull/213))
- Preserved verified climate room layouts when changing control mode, and added explicit verification when remapping a charger limit to amps or assigning ambiguous Enphase profile roles. ([#213](https://github.com/barneyonline/ha-energy-planner/pull/213))

### 🔄 Other changes

- None

## 1.7.4 - 2026-12-09

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Resume Enphase Export Limit tariff control when fresh matching confirmation arrives from the same verified gateway after a timeout. Unresolved requests keep blocking writes, and a new rejection still requires operator action. ([#210](https://github.com/barneyonline/ha-energy-planner/pull/210))

### 🔧 Improvements

- Show the requested and last confirmed Export Limit settings while a request is pending. Record submission time and confirmation delay when the service call time is known. ([#210](https://github.com/barneyonline/ha-energy-planner/pull/210))

### 🔄 Other changes

- None

## 1.7.3 - 2026-12-05

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Compare starting an idle EV charger now with waiting. Defer a cost-driven start when waiting preserves readiness and minimum run and pause times, and starting now offers no clear saving across the applicable solar, tariff, export and battery scenarios. The Decision Summary and EV calendar show the comparison when available. ([#208](https://github.com/barneyonline/ha-energy-planner/pull/208))
- Skip HVAC readback polling when a stop command never reached the Home Assistant service. Commands sent to the service still use confirmation and recovery. ([#207](https://github.com/barneyonline/ha-energy-planner/pull/207))

### 🔧 Improvements

- Find feasible lower-cost EV charging schedules by evaluating whole charging windows in Split and Adaptive mode and contiguous fixed-power runs across all strategies. ([#208](https://github.com/barneyonline/ha-energy-planner/pull/208))
- Reduce repeated tariff, EV battery and solar calibration work during planner refreshes. Release Recorder training locks after permanent removal once outstanding work finishes. ([#207](https://github.com/barneyonline/ha-energy-planner/pull/207))

### 🔄 Other changes

- None

## 1.7.2 - 2026-12-03

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Allow Daikin cooling preconditioning when different zone targets fit within the shared head's temperature range, while preserving each room's target and cooling equipment offset. ([#205](https://github.com/barneyonline/ha-energy-planner/pull/205))
- Keep cooling the remaining Daikin zone when a delayed setpoint adjustment arrives for a zone that has already finished. ([#205](https://github.com/barneyonline/ha-energy-planner/pull/205))

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.7.1 - 2026-12-03

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Reduce Home Assistant Recorder storage for eight planner sensors by omitting repeated diagnostic attributes from new history rows. Recorder still keeps sensor states and key health, recovery, charging, and forecast evidence. Live dashboards and templates retain the detailed attributes. Existing history follows Recorder's configured retention. ([#203](https://github.com/barneyonline/ha-energy-planner/pull/203), [Recorder history details](https://github.com/barneyonline/ha-energy-planner/blob/987c8d249f36546be9725457db63a77f19d5f46e/docs/entity-publication.md#recorder-history-for-planner-status-sensors))

### 🔄 Other changes

- None

## 1.7.0 - 2026-11-28

### 🚧 Breaking changes

- Automatic HVAC control and restoration require observed device feedback. Climate entities that report assumed state, including Daikin Infrared, can no longer confirm mode or setpoint changes for Energy Planner. ([#199](https://github.com/barneyonline/ha-energy-planner/pull/199))

### ✨ New features

- None

### 🐛 Bug fixes

- Preserve manual HVAC Off and other user changes through feedback outages and reloads. Start the minimum cycle and rest intervals from observed mode feedback, including when it matches an earlier assumed report. ([#200](https://github.com/barneyonline/ha-energy-planner/pull/200))
- Preserve EV charging capacity reservations through startup, reload, delayed feedback and clock corrections. Recheck fresh charger feedback before releasing capacity or lowering a reserved limit. ([#201](https://github.com/barneyonline/ha-energy-planner/pull/201))

### 🔧 Improvements

- Reduce Decision Summary work by sharing thermal history filtering within each read and reusing parsed load timestamps. ([#198](https://github.com/barneyonline/ha-energy-planner/pull/198))
- Reduce planner overhead by coalescing bursts of EV feedback, reusing tariff digests, staging smaller history payloads and preparing EV scheduling inputs once per search. ([#201](https://github.com/barneyonline/ha-energy-planner/pull/201))

### 🔄 Other changes

- Prepare for Home Assistant 2026.12 while retaining the 2026.11.0 minimum. If your custom Recorder database name or SQLite path contains a literal percent escape, check the URL encoding and verify that Planner can still read its history after upgrading. [Recorder upgrade guidance](https://github.com/barneyonline/ha-energy-planner/blob/2710b18/docs/ha-2026.12-compatibility.md#custom-recorder-urls-may-open-a-different-database)

## 1.6.0 - 2026-11-22

### 🚧 Breaking changes

- Require Home Assistant 2026.11.0 or newer. Update Home Assistant before installing this Energy Planner release. ([#192](https://github.com/barneyonline/ha-energy-planner/pull/192))

### ✨ New features

- None

### 🐛 Bug fixes

- Repair the rolling Export Limit allowance after a clock correction, including after the control mapping changes. ([#188](https://github.com/barneyonline/ha-energy-planner/pull/188))
- Keep forecast refreshes running when a provider reports an out-of-range forecast interval. ([#188](https://github.com/barneyonline/ha-energy-planner/pull/188))
- Reject conflicting half-hour Export Limit declarations and tariff timestamps outside the supported UTC range. Revalidate edited tariff rows before using a cached Export Limit decision. ([#189](https://github.com/barneyonline/ha-energy-planner/pull/189))
- Revalidate cached Export Limit tariffs when a nested field changes type, including a numeric price replaced by a boolean. ([#190](https://github.com/barneyonline/ha-energy-planner/pull/190))
- Pause synchronized HVAC takeover when native Daikin zones omit setpoints in Dry mode, and preserve safe restoration and reporting of genuine target faults. ([#191](https://github.com/barneyonline/ha-energy-planner/pull/191))
- Pause installer retries without spending an attempt when gateway settings or tariffs become unusable, and keep gateway identity problems visible while Export Limit is deferred. ([#195](https://github.com/barneyonline/ha-energy-planner/pull/195))
- Preserve the Export Limit cooldown across clock corrections and control remaps, and continue reconciliation when inactive controls have invalid timing metadata. ([#195](https://github.com/barneyonline/ha-energy-planner/pull/195))
- Discard plans when tariff data changes during publication. Recheck tariffs during arming and resume prior startup recovery after a rejected replacement arm. ([#195](https://github.com/barneyonline/ha-energy-planner/pull/195))
- Preserve manual EV limits during Charge Now rollback and cancel unsent Export Limit changes when Automatic Control is turned off. ([#195](https://github.com/barneyonline/ha-energy-planner/pull/195))
- Recheck live control authority before the first HVAC takeover command. ([#195](https://github.com/barneyonline/ha-energy-planner/pull/195))

### 🔧 Improvements

- Show the EV price policy when the import price limit is enabled. Show the emergency price and budget only with Departure priority. Saved values are retained when the controls are hidden. ([#192](https://github.com/barneyonline/ha-energy-planner/pull/192))
- Show Home Assistant's reported unit alongside live climate temperatures in Current state. ([#192](https://github.com/barneyonline/ha-energy-planner/pull/192))
- Rename the Climate control active entity in place so its ownership updates continue under the new entity ID. ([#192](https://github.com/barneyonline/ha-energy-planner/pull/192))
- Link vehicle target migration repairs to their config entry. Startup adopts older notices, preserves ignored repairs that still need migration, and removes stale notices. ([#164](https://github.com/barneyonline/ha-energy-planner/pull/164))

### 🔄 Other changes

- None

## 1.5.0 - 2026-11-14

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Retry verified temporary Enphase Export Limit failures with a bounded, restart-safe budget. Recovery uses the latest tariff and requires a compatible Enphase write guard. ([#184](https://github.com/barneyonline/ha-energy-planner/pull/184))
- Preserve operator disarm across interrupted Export Limit recovery, and verify gateway identity before retrying, restoring, or confirming a pending change. ([#185](https://github.com/barneyonline/ha-energy-planner/pull/185))
- Let Resume retire an expired Export Limit request after a verified gateway replacement. Keep the original attempt on record, and refund identity-bound requests refused before sending. ([#185](https://github.com/barneyonline/ha-energy-planner/pull/185))

### 🔧 Improvements

- Keep scheduled refreshes on time during frequent input changes and reduce repeated tariff, EV forecast, and calendar processing. ([#186](https://github.com/barneyonline/ha-energy-planner/pull/186))

### 🔄 Other changes

- None

## 1.4.14 - 2026-11-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Send EV stops promptly when charging feedback shows active charging and the charger switch still reports Off. ([#181](https://github.com/barneyonline/ha-energy-planner/pull/181))
- Retain all owned Daikin settings when an Off-start restoration is interrupted. Once the head is confirmed Off, verify recovery without restarting the scheduler guard or changing modes. ([#182](https://github.com/barneyonline/ha-energy-planner/pull/182))
- Let planning continue while Export Limit reconciliation runs. Keep other device actions and EV safety stops eligible, and retry export restoration when its cooldown expires during reconciliation. ([#182](https://github.com/barneyonline/ha-energy-planner/pull/182))
- Check a reconciled Export Limit plan when turning on Automatic Control or arming production control. Skip export reconciliation for disabled mappings with no retained ownership. ([#182](https://github.com/barneyonline/ha-energy-planner/pull/182))
- Keep production control stopped when an older Enable or Arm request finishes after a newer Disable or Disarm request. ([#182](https://github.com/barneyonline/ha-energy-planner/pull/182))

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.4.13 - 2026-11-09

### 🚧 Breaking changes

- Confirmed calendar history is limited to 365 days and the newest 1,000 records. Older or excess records are removed during history normalization, including on load.

### ✨ New features

- None

### 🐛 Bug fixes

- Preserve outage grace after healthy unchanged forecast polls, keep grace fixed through flapping until sustained recovery, and retain fresh legacy attribute forecasts when the hourly service fails.
- Retain confirmed, otherwise-safe climate ownership during brief advisory weather outages using in-memory last-good forecasts during an outage grace of at most 15 minutes, capped by the original evidence's freshness deadline. Keep schedules suppressed through safe coast transitions, preserve degraded weather confidence and original evidence age, and restore control on expiry or safety/ownership loss. Cached weather cannot acquire control, restart or reverse HVAC, extend a run, reopen a closed zone or increase demand.
- Retain the newest confirmed calendar history by timestamp when loading unsorted legacy records, so delayed older outcomes cannot evict newer confirmations.

### 🔧 Improvements

- Bound decision fingerprints and confirmed calendar history (365 days / 1,000 records), select published tariff boundaries after complete source validation, and fetch advisory weather outside the planner lock even when configuration changes. Preserve climate search coverage for 24-hour heating and cooling horizons.

### 🔄 Other changes

- None

## 1.4.12 - 2026-11-07

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep shared HVAC coast ownership and schedule suppression when an owned, confirmed closed completed zone is beyond the opposite comfort boundary and recovering passively. Continue room monitoring and hand off on worsening excursions, recovery demand or lost isolation evidence; preserve original restoration baselines.

### 🔧 Improvements

- Replace the integration branding with the cleaner planning calendar, using the banner colours for solar, battery and EV charging. Include light/dark and high-resolution icon and logo variants.
- Complete and enforce exact 100% statement and branch coverage across the integration, with additional boundary and failure-path tests.

### 🔄 Other changes

- Correct Codecov source matching across reporting jobs while keeping producer code out of the credentialed reporting checkout.

## 1.4.11 - 2026-11-06

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent false incomplete-horizon failures at Amber half-hour tariff boundaries by normalizing only the exact duration/end-backed first-second convention and honoring declared interval ends. Retain fail-closed handling for real gaps, stale sources and invalid metadata; add bounded validity retries and compact source/gap diagnostics.

### 🔧 Improvements

- Reduce entity publication work: avoid constructing unrelated events from reconciled calendar history, normalize Recorder attributes in one pass, and hash pending AI advice once per read. Preserve complete calendar history, diagnostic contents, Recorder budgets and current-plan safety checks.
- Account for the complete refresh lifecycle in elapsed-time diagnostics, including lock waits and final storage flush. Keep planning responsive behind busy control transactions with conservative deferred export reconciliation.

### 🔄 Other changes

- Simplify maintenance to source-repository workflows, add release-candidate packaging, and isolate coverage reporting from untrusted candidate checks.
- Add a reproducible Docker development environment with pinned dependencies and reusable test containers.
- Fix stalled Home Assistant 2026.11 runtime checks by initializing test config entries before registry loading; bound CI jobs and report blocked-thread stacks.
- Remove cloud development and refresh timing details from the README; require an explicit user request for future README changes.

## 1.4.10 - 2026-11-01

### 🚧 Breaking changes

- None

### ✨ New features

- Add opt-in synchronized AirBase preconditioning from Off when fresh vendor readback proves complete heating/cooling head and zone memories. Disabled by default; enable **Allow safe Off starts (AirBase)** in Climate policy settings after upgrading. Persist immutable mode-aware restoration and separate attempt snapshots before writes; restore the changed mode before the original remembered mode and Off power. Unsupported or incomplete capability stays blocked, and interrupted restoration retains evidence for bounded operator recovery without repeated mode cycling.

### 🐛 Bug fixes

- Enforce at least five minutes between Export Limit setting changes, including restoration and resumed retries. Start a full wait when Planner observes matching confirmed readback, retain dispatch reservations across restart/reload and entity aliases, and re-evaluate the latest tariff when eligible. Diagnostics, next actions and planned calendar entries show the cooldown and next eligible time. Preserve restoration event identity through clock recovery and crash replay, and account for confirmed limits in export and cost projections while changes are deferred.

### 🔧 Improvements

- Declare the config-entry-only schema to resolve the hassfest warning, follow the latest hassfest image explicitly, and classify Energy Planner in the Energy Marketplace category.
- Retain smoke console and warning reports on success and failure, reject unexpected validation warnings, and use deterministic weather and restored thermostat fixtures. Update CI artifact uploads to Node 24, pin the Ubuntu runner, and upload generated Codecov reports without unrelated collection probes. Document remaining upstream and environment notices without disabling verification or weakening typing and coverage checks.
- Reduce calendar and next-actions rendering work for fragmented EV schedules and large action evidence. Share action details within each calendar read, avoid traversing evidence that will be omitted, and reduce repeated history comparisons while preserving fresh state and all confirmed history.

### 🔄 Other changes

- Refresh the README with Planning Hub light and dark banners, matching social artwork and a renderer for all 18 wiki banners, fresh Home Assistant screenshots in both themes, concise features, a compact expandable gallery, a direct HACS link and visible footer badges. Preserve detailed operating notes in the linked planning and control guide.

## 1.4.9 - 2026-10-31

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent newly exposed mode-specific zone targets from becoming original HVAC restoration baselines across refresh/reload. Reject synchronized takeover before device writes when targets are hidden or the original head mode cannot establish reversible zone control. Preserve incompatible legacy pending settings after confirmed shutdown, expose an operator recovery blocker, and document a bounded manual handoff without automatic mode probing or clamping. This conservatively blocks new synchronized starts from off and changes between heating and cooling. Keep per-refresh rollback targets separate from original lifecycle settings, and retain health diagnostics for legacy non-mapping main snapshots.
- Keep missing, unknown or unavailable HVAC head and zone feedback, and availability recovery, from starting or extending manual override. Preserve original restoration settings and uncertain-command recovery, refresh control health, and retain protection for actual control changes and explicit overrides, including fresh user mode or zone-power commands across intermediate outage feedback and recovery.
- Prevent an owned head-mode restoration from mistaking a disabled zone’s valid remembered-target feedback for a manual override. Recognition requires captured command evidence and matching live readback, expires from the original issue time, and preserves explicit user/automation changes and original restoration baselines.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.4.8 - 2026-10-26

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Require room demand or qualified recent passive trends before new fallback preconditioning, regardless of the current equipment mode. A running heater cannot justify preheating comfortable rooms to 24°C. Recheck both heating and cooling demand before executing queued acquisitions, while preserving owned lifecycle continuation and normal comfort control.
- Keep mapped-room drift and coast predictions unknown without qualified per-room evidence instead of inventing a 0.5°C/hour trend from outdoor temperature.
- Select qualified retained thermal evidence for an explicitly proposed HVAC preparation regime while equipment is idle. Match sensor, controller, topology, open subset and equipment setpoints in fallback and economic candidate timing; retain legacy windows without giving opaque metadata prospective authority. Distinguish retained qualification, current readiness and candidate compatibility in diagnostics.
- Qualify matching partial-zone preparation using active rates only for rooms whose dampers will open. Satisfied closed rooms no longer force configured fallback timing; their finishing temperatures remain unknown.

### 🔧 Improvements

- Include observed equipment mode and evaluated peak time in direction diagnostics. Document the 26 October live input assessment and evidence limits.

### 🔄 Other changes

- None

## 1.4.7 - 2026-10-26

### 🚧 Breaking changes

- None

### ✨ New features

- Add a preconditioning direction setting: Automatic, Cooling only or Heating only, enforced in both planning paths and before execution while preserving original-state restoration.

### 🐛 Bug fixes

- Preserve HVAC minimum cycle/rest timing after confirmed planner stops across restoration, tariff lifecycles and reload. Enforce automatic restart and direction-change deadlines in both planning paths and before service dispatch, without delaying safe restoration or extending dwell for target/zone continuations. Retire cancelled unsent commands, require matching mode feedback or confirmed baseline compensation for unresolved writes, reuse persisted confirmation without repeating compensation, and remove blocked fallback load before EV scheduling.
- Prevent cold weather alone from selecting fallback heating of comfortable mapped rooms. Respect existing equipment direction, require room demand or recent qualified passive evidence from idle, and leave conflicting room needs with normal comfort controls. Diagnostics explain the direction evidence and unknown projections.
- Preserve safety-blocker reporting when room direction evidence finds no demand, including low confidence, manual overrides, occupancy and missing inputs during independent-zone fallback.
- Preserve Daikin-based fallback heating when zone mappings contain only humidity, presence or comfort settings; continue blocking acquisition when an explicitly configured room temperature sensor fails.

### 🔧 Improvements

- On Home Assistant 2026.11 or newer, show EV maximum import price and low-price charging thresholds only when their respective toggles are enabled. Retain saved thresholds while hidden; older supported versions continue to show both fields.

### 🔄 Other changes

- None

## 1.4.6 - 2026-10-23

### 🚧 Breaking changes

- None

### ✨ New features

- Support a four-hour base HVAC preconditioning lead through the normal options form. Both base and learned-maximum leads accept 0–360 minutes, with the maximum at least the base. Preserve the 90/180-minute defaults, saved values, zero disabling, and all existing tariff, comfort and execution gates.
- Add bounded per-zone cooling equipment compensation for explicitly verified independent zones. Keep room comfort goals separate from equipment targets, derive a compatible shared-head target, and confirm live capabilities and sequential target writes before applying compensation.

### 🐛 Bug fixes

- Keep future preconditioning replacements pending and remove cancelled future windows without reporting a missed execution. Clear persisted premature replacement reports only when later, untimed or matching acquisition evidence is absent; preserve actual failures across older planning snapshots, rollback and reloads. Acquisition-start reporting persists with provisional ownership until the outcome arrives without proving fulfillment. Execution confirmation and genuine missed-window evidence remain required.
- Validate compensated cooling targets against confirmed cooling-mode bounds and steps, allowing supported mode changes or an off head's remembered mode without applying the previous mode's limits to the new target.
- Preserve an equipment offset stored on either paired zone alias when opening and saving the compensation form, and keep room goals separate from equipment targets in calendar and action descriptions.
- Preserve compatible thermal-learning evidence across normal zone closures, reopenings and reloads. Separate static source identity from stable airflow/equipment regimes; reject windows spanning a transition without deleting previous evidence, and select only evidence for the current regime.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.4.5 - 2026-10-21

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Stop daylight preference selecting expensive peak-period EV charging when cheaper eligible charging can meet readiness. Compare candidate costs after physical readiness validation, preserve cheaper retained night schedules, and report when readiness or physical validation chooses another candidate.
- Remove an unsupported cost-neutrality claim from combined daylight and ready-by charging explanations when physical validation changes the estimated cost.
- Keep Current load forecast values and model attributes aligned with the committed plan while a refresh replaces its forecast history bucket. Prevent brief unknown-state pulses during successful refreshes without substituting another plan's evidence or hiding missing data and refresh failures.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.4.4 - 2026-10-20

### 🚧 Breaking changes

- None

### ✨ New features

- Add optional independent heating/cooling zone completion with explicit controller pairing and verified minimum-airflow combinations, fresh room feedback, persisted pause intent, 0.3°C hysteresis and a ten-minute restart dwell. Preserve original restoration baselines and stop the shared head before removing its last airflow path; unsupported systems retain the existing handoff.

### 🐛 Bug fixes

- Clear a false missed-preconditioning diagnostic when a tariff tail update changes the lifecycle ID but the same preparation episode has confirmed execution. Failed or unconfirmed replacements remain unfulfilled.
- Honor vehicle-side EV charging suspension without repeated automatic start timeouts. Persist the wait across planner stops and restarts, retain uncertain safety ownership, and keep SOC readiness separate from charger permission.

### 🔧 Improvements

- Expose per-zone preparation, input freshness, restart blockers and topology limitations. Keep independently changing zone sets out of unvalidated economic savings predictions and thermal observation windows. Defer incompatible zone restoration targets without repeatedly opening and closing their actuators. Preserve the economic degradation guard when away-off ownership could otherwise start a new fallback cycle.

### 🔄 Other changes

- Restore persisted control ownership before smoke-test startup assertions, avoiding checks against incomplete recovery state.

## 1.4.3 - 2026-10-19

### 🚧 Breaking changes

- None

### ✨ New features

- Add a **Climate control active** binary sensor that follows HVAC ownership during acquisition, preconditioning, coast and pending restoration, so other automations can yield before changing the shared unit.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- Wait for initialized synthetic inputs before the packaged compatibility smoke test requests its first plan, avoiding startup-order failures in CI.

## 1.4.2 - 2026-10-19

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Accept Amber's declared 30-minute Export Limit tariff intervals with first-second starts (for example, 12:30:01–13:00:00), using contiguous half-hour control windows while retaining rejection of malformed durations, gaps and overlaps.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.4.1 - 2026-10-19

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep tariff and preconditioning boundaries stable across refreshes; account for partial intervals in EV, battery, climate and site-energy estimates.
- Handle split intervals in daylight/continuous EV scheduling, elapsed PV calibration and measured climate observation comparisons.
- Weight forecast confidence and load coverage by elapsed time; preserve confirmed climate phase identity across calendar-label upgrades.
- Avoid rounding exact eight/twelve-hour forecast coverage below its safety threshold when tariff boundaries differ by seconds.
- Preserve unrelated control ownership and pending gateway confirmation when HVAC timing or room-feedback configuration changes.
- Render climate phase durations separately from command deadlines, distinguish planned and confirmed activity, and explain occupancy handoffs accurately.

### 🔧 Improvements

- Explain fallback lead times and unknown finishing temperatures while heating/cooling rates are learning; highlight pending export-limit gateway confirmation separately from input health.

### 🔄 Other changes

- None

## 1.4.0 - 2026-10-18

### 🚧 Breaking changes

- Require Home Assistant 2026.10.0 or newer.

### ✨ New features

- None

### 🐛 Bug fixes

- Retain confirmed Export Limit baseline restorations in calendar history with the restored setting and an explicit restoration label, including delayed feedback and reload recovery, without duplicating confirmations or recording failed requests and no-op releases as device actions.

### 🔧 Improvements

- Import Probatio directly for schemas and use the current binary-sensor
  device-class import.
- Use Home Assistant's migration retry API directly and remove obsolete restart
  recovery paths, translations and compatibility tests.
- Remove the retired EV Smart Charging adapter import alias; callers use the
  direct charger adapter.
- Remove unused state readers, planning helpers and legacy options-schema wrappers
  with tests that exercised only retired paths.
- Avoid copying entire mappings when compacting oversized entity attributes.

### 🔄 Other changes

- Reduce the README to an overview, quick installation and compatibility guide; move detailed setup, vehicle profiles, safety, calendar history, recovery and Export Limit guidance into the wiki and refresh outdated instructions.

## 1.3.7 - 2026-10-18

### 🚧 Breaking changes

- None

### ✨ New features

- Add per-zone temperature sensor selectors and shared room comfort/completion feedback.
- Enable source-specific heating/cooling learning with diagnostics and bounded partial preconditioning.
- Default preconditioning lead is 90 minutes; qualified rates can extend it up to 180 minutes without replacing saved settings.

### 🐛 Bug fixes

- Protect every mapped room before climate takeover and reject unavailable room
  comfort helpers or invalid mappings. Keep adaptive tariff searches inside their
  maximum lead, skip already-complete preparation and expire individual thermal
  and measured-load observations before determining readiness. Use actual sensor
  report intervals, per-room coast limits and each economic candidate's deadline.
  Preserve qualified measured-load estimates when temperature learning is disabled,
  and combine shared-unit measurements across rooms without duplicate credit or
  depending on the first room's availability.
- Keep the external climate scheduler guard active through each Daikin command's
  bounded confirmation and classifier settling interval, preventing delayed
  target feedback from becoming a false manual override. Renew before sequential
  writes, preserve longer shared timers and original reload deadlines, and retain
  explicit user overrides. Skip explicitly idle automation refreshes, retire
  cancelled unsent intents, and reconcile accepted commands before compensation
  when recovery guard helpers fail. Charge helper setup time to the original
  recovery deadline so expired feedback cannot be confirmed.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.3.6 - 2026-10-17

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Allow delayed Daikin mode feedback to restore its remembered temperature before
  the separate target command, without creating a false manual override. Wait
  30 seconds initially, then reconcile device readback until 180 seconds after
  issue without duplicate writes. Persist uncertain commands and original restoration
  settings across reloads, including service timeouts, while preserving manual overrides.
- Recheck manual changes after command-intent persistence, scope restoration checks
  to the affected entity, confirm zone targets sequentially, and reconcile accepted
  mode writes before rollback so late feedback cannot undo restoration.
- Preserve pending climate activation evidence through reload and retain the latest
  uncertain command through failed acquisition or release, without resurrecting
  an already settled intent or replacing the original restoration baseline.
- Use conservative household-load fallback when a numeric source sample is stale
  or its sampling clock is invalid, preserving the original outage deadline across
  repeated publications and reloads.

### 🔧 Improvements

- Default household-load fallback to six hours, support up to 24 hours, and upgrade
  earlier positive settings below six hours once. Scheduled EV starts remain
  available with conservative capacity, observed current ceilings and normal
  vehicle, price, target and recovery checks.

### 🔄 Other changes

- None

## 1.3.5 - 2026-10-16

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent delayed Daikin zone target synchronization from falsely activating manual
  override just after the head command's readback window. Exact zone bounds clamps
  receive bounded settling time and polling margin after the first confirmed head
  temperature. Missing zone targets and availability can recover using captured
  targets; combined or split mode feedback in either order requires confirmed
  activation evidence, including feedback linked to that activation's context.
  Later mode/off commands retire older activation proof across restore transactions
  and zone aliases; unconfirmed or failed reactivation cannot revive that proof.
  Current device readback and explicit user/automation attribution retain priority.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.3.4 - 2026-10-15

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Clear stale restore warnings after confirmed EV stops, climate releases and Export Limit restoration readback. Full restores also clear device-specific warnings; partial or pending recovery retains unresolved alerts across reloads.
- Retain failed notification dismissals and combined-warning updates for retry on refresh or reload, without device commands; serialize retries with concurrent restoration outcomes.
- Refresh EV feasibility warnings from the current plan, retire obsolete EV alerts when control is disabled, and prevent superseded startup reports or removed entries from leaving stale notifications.
- Retain bounded climate command feedback after a readback timeout so delayed
  thermostat updates do not create a false manual override or discard restoration settings.
- Enforce EV charging lease expiry throughout start confirmation and retries,
  stopping an uncertain or late start instead of accepting it after its deadline.
- Use authoritative EV sample timestamps for telemetry and power-limit confirmation;
  cached readings cannot become fresh through Home Assistant reports.
- Reserve fresh observed EV power above the configured charging rate, retaining
  the higher load through rejected starts until a confirmed reduction or stop.
  Preserve the safety refresh when the initial capacity save fails.
  Apply command confirmations before bookkeeping waits so newer power evidence survives.
  Retain power peaks from queued state events without undoing newer confirmed reductions.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.3.3 - 2026-10-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Preserve planner-owned EV charging when delayed or recovered charger feedback matches the current active plan. Protect newly issued starts during activation and only report interruptions when a stop command was dispatched. ([#110](https://github.com/barneyonline/ha-energy-planner/pull/110))
- Apply the persisted ten-minute failed-stop backoff to automatic scheduled EV stops and auto-start compensation, including across refreshes, reloads and vehicle policy changes. Explicit manual stops remain available; checks that dispatch no command consume no action allowance. ([#110](https://github.com/barneyonline/ha-energy-planner/pull/110))
- Respect disabled Enphase Profile control during startup recovery, configuration changes and safe-state restoration. Unowned profiles remain unchanged and cannot block automatic re-arming; previously owned profile baselines still restore safely. ([#111](https://github.com/barneyonline/ha-energy-planner/pull/111))

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.3.2 - 2026-10-10

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Prevent climate overrides, Export Limit feedback and Resume control from deadlocking on planner/command locks. Publish stale planning and export execution blockers in status and diagnostics.
- Automatically reconcile unexpected Export Limit and slew-rate changes with the current tariff, retire superseded restoration baselines and recover saved external-conflict pauses after fresh, settled readback. Pending and unconfirmed commands remain protected against duplicate writes.
- Merge adjacent Plan calendar Export Limit intervals with the same setting and label planned windows separately from confirmed actions, including saved history. Each interval's tariff price remains available in the event description.

### 🔧 Improvements

- Bootstrap pinned test tools in disposable Docker validation containers, including current stable images that omit pytest.

### 🔄 Other changes

- None

## 1.3.1 - 2026-10-03

### 🚧 Breaking changes

- None

### ✨ New features

- Add HVAC power source provenance, per-mode validation rejection diagnostics and a durable, isolated climate transaction audit.

### 🐛 Bug fixes

- Allow mapping the Enphase Export Limit Select entity, resolve its matching sensor for confirmed readback, and clarify export-only operation with optional Profile mapping and Profile control off. Existing sensor mappings remain supported; sensor/Select aliases cannot assign the same gateway Export Limit control to separate planners.
- Coast immediately when a preconditioning target is reached, retain original restoration settings, correlate legacy windows by tariff lifecycle, and restrict intentional observations to qualified measured comparisons.
- Restore dependent Daikin main/zone targets with authoritative readback, retain recovery context after partial shutdown, and classify issued-command feedback through bounded settling without hiding conflicting manual changes.
- Keep mixed damper/zone recovery from restarting a restored main unit, preserve unrelated learning when power provenance is declared, migrate learning-era observation counters, and retain compatible outcome readbacks in the climate audit.
- Limit coupled zone feedback to required bounds clamps, shut down interrupted acquisitions even when the scheduler guard fails, retain completed rollback steps without replacing original baselines, and respect declared tariff intervals when forecast gaps fill.
- Retire completed-command feedback expectations on manual supersession and confirm already-restored main/zone targets without restarting the unit.
- Build release ZIP/checksum assets without requiring an operating-evidence attachment; retain version checks and packaged runtime smoke validation, and allow rebuilding assets for an existing release tag.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.3.0 - 2026-10-02

### 🚧 Breaking changes

- None

### ✨ New features

- Add independent, opt-in Enphase Export Limit automation: negative half-hour export prices request 0 W, zero or positive prices disable the limit, with gateway confirmation, durable baseline restoration and export-only activation. Existing Enphase profile settings remain unchanged.

- Preserve confirmed Plan calendar activity across replans and Home Assistant restarts, including short activity between replans. History excludes skipped, failed, and unconfirmed plans, has no automatic expiry, and labels estimated end times.

### 🐛 Bug fixes

- Use one stateful charger switch for both EV start and stop commands; remove separate start/stop fields and button dispatch. Upgrades remove retired mappings while preserving the configured switch and saved recovery evidence. Installations with only separate controls must configure a switch (or `input_boolean` helper).
- Exclude EV checks that never dispatched a command from the rolling action allowance and remove older missing-control retry counts on reload. Preserve explicit dispatch evidence so partial commands followed by charger target loss still consume allowance after reload.

- Prevent Home Assistant startup climate feedback from enabling manual override; explicit user changes and override controls remain effective during startup.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.2.0 - 2026-09-26

### 🚧 Breaking changes

- Remove the Charge now (1 hour), Stop charge now, and Resume climate planning button entities; the corresponding integration actions remain available.

- Require Home Assistant 2026.9.0 or newer.

### ✨ New features

- Add a Recovery sensor explaining consumption timestamp blockers, sample ages and limits, and automatic startup recovery progress.

- Add configurable consumption recovery sample age and staged single-sample recovery diagnostics.

### 🐛 Bug fixes

- Reuse validated battery forecast inputs within each EV search, avoiding repeated work across candidate schedules while retaining the five-second performance gate.

- Allow 30 minutes for startup dependencies before fallback notifications and startup recovery warnings, and avoid weather and device service calls targeting missing or unavailable entities. Runtime safety checks remain immediate.

- Recover blocked legacy vehicle-target migrations through Repairs, with restart guidance on Home Assistant 2026.9 and immediate migration retry on supported newer versions. Reject edits during migration and protect configurations from newer integration versions.
- Retain an older first recovery sample for pairing with a fresh newer reading, avoiding repeated resets on delayed cloud sensors.
- Retain the recovery wake-up across failed or superseded plan refreshes until a healthy plan commits.

### 🔧 Improvements

- Allow bounded degraded recovery after 90 seconds of stable single-sample observation, retaining original outage limits.
- Wake automatic recovery on a healthy full sensor recovery and require one complete safety validation instead of three timed checks.
- Use current device ownership properties in compatibility tests and retire pre-2026.9 validation workarounds.

### 🔄 Other changes

- None

## 1.1.6 - 2026-09-22

### 🚧 Breaking changes

- None

### ✨ New features

- Add timed Charge now and Stop charge now controls, with a configurable 1–240 minute override that bypasses economic scheduling while retaining capacity, connection, target SOC and charger checks.
- Add an EV charging status sensor showing consumption outages, stable recovery and timed charging intent.

### 🐛 Bug fixes

- Require a successful immediate input refresh before Charge now can start charging, including during Home Assistant refresh cooldown.
- Preserve the original consumption-outage age and charging-power ceiling across replans, flapping readings and reloads.
- Prevent delayed unsolicited-start compensation from reversing an active planner-owned Charge now request.
- Clear interruption alerts after confirmed charging resumes so later interruptions can notify again.

### 🔧 Improvements

- Continue existing EV sessions through eligible consumption outages using the load model's upper estimate plus a 1 kW uncertainty allowance, without increasing charging power or starting new automatic sessions.
- Increase the default bounded load-outage grace to 30 minutes while preserving existing explicit settings, and enforce the earlier outage or Charge now deadline with an execution timer.
- Require two fresh consumption readings at least 60 seconds apart before leaving recovery, without re-enabling disabled controls.
- Separate degraded cost estimates from valid EV evidence and explain safety interruptions through status attributes and deduplicated notifications.

### 🔄 Other changes

- None

## 1.1.5 - 2026-09-20

### 🚧 Breaking changes

- None

### ✨ New features

- Add a Resume climate planning button and action that clear helper and internal manual holds, then report remaining execution blockers.

### 🐛 Bug fixes

- Report failed Resume climate refreshes explicitly instead of returning stale plan status.
- Preserve the EV safety-stop retry gate when compact action accounting is present.
- Report Resume climate planning results after an immediate refresh and deferred execution, including during refresh debounce cooldown, and distinguish expired action-cap evidence from a currently exhausted allowance.
- Anchor climate phase starts to the pre-command state and support confirmed off-state coasting and legacy ownership in the calendar.
- Keep confirmed running calendar starts stable across replans, with a separate start for each climate phase and EV stop/restart.
- Cost continued EV charging conservatively when delivery is uncertain, rather than treating an active command as free; positive power readings now prevent false stall detection from an unchanged energy counter.
- Deliver queued Home Assistant climate feedback before finishing command confirmation, preventing false manual holds on older supported releases.
- Keep main-unit shutdown feedback from creating a false manual climate override when configured zone targets disappear.
- Explain when the EV action cap blocks an otherwise feasible charging schedule, including the configured limit and remaining actions.

### 🔧 Improvements

- Preserve active device ownership when changing action limits, manual-hold duration, or supported EV scheduling policies.
- Keep rolling action allowances independently of the compact audit history and expose usage, remaining actions, and expiry in diagnostics.
- Exclude redundant climate automation suppression from action counts and explain climate cap blockers with the next allowance time.
- Reduce the default manual HVAC override duration from 120 to 60 minutes; existing saved durations are preserved.
- Increase the default configurable rolling 24-hour EV action limit from 4 to 10 and climate action limit from 8 to 12; existing saved limits are preserved.

### 🔄 Other changes

- None

## 1.1.4 - 2026-09-19

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Avoid aborting preconditioning when Daikin main-unit startup restores a deferred zone in its remembered mode before applying the requested heating or cooling mode. Accept the subsequent zone transition during the explicit main-unit mode command, while keeping manual protection outside these bounded command windows.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.1.3 - 2026-09-18

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Explain manual, occupancy, observation-policy, missing restoration-target, and final validation climate blockers accurately instead of describing them as uneconomic or scheduled opportunities. Keep the reason code and explanation aligned when several blockers apply.
- Reconcile late climate outcomes and restart-time ownership confirmation with missed-window history; coasting alone does not count as proof of preconditioning.
- Avoid aborting climate preconditioning as a manual override when Daikin restores a deferred zone target during planner startup with a fresh Home Assistant context. Keep manual protection for unrelated changes.

### 🔧 Improvements

- Add a clear preconditioning status, next step and scheduled start to Decision summary and diagnostics, with legacy candidate measurements and a restart-safe record of the last missed planned window and its execution outcome.

### 🔄 Other changes

- None

## 1.1.2 - 2026-09-17

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep active climate tariff windows stable across refreshes and restarts while rechecking fresh prices and forecast gaps.
- Preserve the original main thermostat baseline through successful preconditioning and coasting, and restore dependent zone temperatures before damper closure or main shutdown. Delayed shutdown still runs if restoration is interrupted by a persistence failure or cancellation.

### 🔧 Improvements

- Separate economic climate learning from legacy preconditioning rejection reasons; expose validation progress, recent execution/release outcomes, and pending restoration in diagnostics and Decision summary, preserving blocker names and saved target values within attribute bounds and tolerating legacy non-mapping HVAC ownership.

### 🔄 Other changes

- None

## 1.1.1 - 2026-09-14

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Show the Energy Planner device and tracked vehicles directly beneath the Energy Planner service, without sub-entry groups. Existing profiles migrate with their identities and settings intact; add, edit, and remove vehicles through Configure. Vehicle changes made while the integration is disabled also migrate pending profiles so setup cannot undo them.
- Simplify EV settings: inherit shared charger power unless a vehicle has an optional override, move the initial SOC-gain estimate into Advanced calibration, and group shared charger controls and policies clearly. Preserve existing vehicle power overrides and hidden legacy settings when saving the planner configuration.
- Prevent concurrent settings updates from queuing duplicate integration reloads that cancel automatic recovery and leave EV and climate control disarmed while Automatic control remains on.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.1.0 - 2026-09-13

### 🚧 Breaking changes

- None

### ✨ New features

- Add tracked vehicle profiles for cars sharing one charger, home-aware identification, automatic swap handling, per-vehicle ready-by and calibration, and a Manual guest-charging mode that resets on unplug. Preserve guest load accounting, clear reservations on confirmed unplug, and update ready-by without interrupting household control. Reset manual charging overrides before planning a replacement car and discard calibration across queued feedback interruptions. Preserve port-disconnect evidence across reloads and handle unplug boundaries after charger-state outages or during pending ownership writes.
- Add automatic climate learning and economic preconditioning comparisons, optional arrival, room, humidity and irradiance inputs, equipment curves, and observation-cycle diagnostics.

### 🐛 Bug fixes

- Harden economic climate lifecycle release, arrival deadlines, room validation, evidence freshness, observation timing and bounded candidate search.
- Preserve exact scheduled phase times and legacy releases; compare both demand uncertainty directions, use learned normal targets and account for room recovery and planned zone activation.
- Stop presenting a climate tariff difference as a monetary saving; economic savings are recorded once per lifecycle.
- Prevent telemetry from charging the EV session budget again after a confirmed stop, including while capacity remains reserved for recovery.
- Stop charging when a charging lease expires even if the saved baseline was on, end spending accrual after a confirmed stop despite failed limit restoration, and preserve selected daylight preferences when comparing retained schedules.
- Preserve active Continuous charging and low-price charge-now requests across every candidate, include measured stalls in learned duration, and distinguish immature measurements from the model actually used.
- Keep EV emergency spending conservative with delayed energy reports and prefer feasible normal-price windows before spending on emergency slots.
- Learn performance relative to commanded charging power, accept native watt limits, release capacity after delayed power confirmation, and retain failed original-limit restoration for retry.

### 🔧 Improvements

- Plan EV charging around conservative household capacity and a configurable readiness buffer, with bounded cost search and optional home-battery opportunity-cost evaluation.
- Learn charging performance from optional power/energy observations; expose completion, capacity, spending, and schedule-change evidence.
- Add adaptive schedule stability, opt-in emergency price/budget authority, and guarded Home Assistant number-entity charging limits while retaining existing price ceilings and continuous preferences.

### 🔄 Other changes

- None

## 1.0.2 - 2026-09-12

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep corrective heating and cooling preconditioning active at the starting comfort boundary instead of cancelling on the next plan; retain opposite-boundary and coasting comfort handoffs.
- Defer unavailable or out-of-range climate zone restores without repeatedly issuing invalid commands or restarting the scheduler guard; retain original targets for recovery.
- Show unresolved climate restoration as degraded Plan health with pending-target details.
- Suppress transient input warnings during a bounded Home Assistant startup grace while retaining immediate safety checks and warning on persistent outages.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 1.0.1 - 2026-09-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Expired climate comfort holds no longer masquerade as active ownership and repeatedly release already-released control. Eligible preconditioning resumes at hold expiry, while future holds and unresolved restoration remain protected.
- Preserve Solcast interval estimates as kW when their daily sensor reports kWh, preventing doubled solar forecasts and false grid-export-limit warnings. Explicit power units remain respected, and interval energy units still convert to average power. Calibration models and training snapshots from the previous conversion are invalidated once and rebuilt from new evidence.
- Defer temperature synchronisation for off climate zones with no exposed target instead of blocking all climate control. Deferred zones receive no target writes through takeover, retries, and rollback; command-linked target recovery no longer looks like a manual override, while unrelated user changes remain protected; active zones with missing targets still block takeover.
- Solar forecasts remain valid through their final interval and across midnight
  when the configured tomorrow forecast supplies current coverage. Missing or
  expired forecast coverage continues to block unsafe plans. Malformed dated
  records cannot let old untimestamped values bypass the freshness timeout.

### 🔧 Improvements

- Availability warnings identify known issue codes and mapped entities, with
  per-input recovery durations and no repeated messages for unchanged outages.
  Reason changes retain the original outage start and only log a recovery when
  all issues for that input clear.
- Current load forecast attributes and diagnostics explain whether the model
  is bridging a sensor outage, the remaining grace time, and why fallback is
  unavailable. The default 10-minute grace and safety requirements are unchanged.

### 🔄 Other changes

- None

## 1.0.0 - 2026-09-05

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Disarming restores planner-owned HVAC zones and automations before saving
  the disarmed state, so storage failures cannot prevent that restoration.
  Failed saves remain visible and retryable, including unresolved restoration.
- Continuous EV charging compares whole-window energy costs instead of summed
  price ranks, including partial final slots and solar opportunity cost while
  retaining configured carbon preferences and active-session continuity.
- Failed Home Assistant Store writes now block new device acquisitions instead
  of being mistaken for durable recovery evidence. Dirty generations are retried,
  cancelled writes are drained, and shutdown writes are acknowledged explicitly.
- Startup recovery backs off after persistent errors and respects shutdown or
  disabled automatic control before retrying.
- Older EV configurations can repair a missing vehicle target-SOC mapping through
  Reconfigure without deleting the entry or its recovery state.
- Newly created AI Task providers can now be used by Explain while their initial
  Home Assistant state is `unknown`; missing and explicitly `unavailable`
  providers remain blocked.
- Enphase control now durably records the original profile before sending a
  command and retains restoration evidence after cancellation or uncertain
  acceptance. Repeated acquisitions preserve the original profile.
- Device commands and restoration have explicit dispatch deadlines. Weather
  providers also have a deadline, with fresh cached forecasts used when available.
- Reload and cancelled setup now drain entry-owned work and remove deferred
  notifications so an old coordinator cannot act after teardown.
- EV options validate the complete proposed configuration, allowing charger
  controls and Keep charger on to be changed together.
- Device migration uses registry APIs available on the minimum supported Home
  Assistant release and preserves unrelated devices and other entries.
- AI provider errors no longer cause a duplicate request; response parsing is
  bounded before processing, and cancelled attempts remain accounted for.

### 🔧 Improvements

- Added real storage-failure and fresh-runtime restart tests for EV, HVAC, and
  Enphase, overlapping multi-EV start/stop tests, exhaustive small charging-cost
  comparisons, decision replays across repricing/manual overrides/stale-input
  recovery, and autumn repeated-hour ready-by coverage.
- Entry deletion cleans resolved per-entry history and retains uncertain recovery evidence.
- Added previous-release setup/reload/restart fixtures, a branch regression gate,
  centralized compatibility versions, weekly runtime checks, deterministic release
  ZIP/checksum validation and package installation smoke tests.
- Refreshed setup, service examples, support/upgrade/rollback contracts and issue
  forms; archived the obsolete specification. Stable 1.x publication requires a
  completed operating-evidence record. The HA minimum remains 2026.6.0 and the
  pinned validation baseline is now 2026.9.0.
- History training runs in the background with source and lifetime checks before
  publication. Failed EV history imports back off, and indexed calibration and
  forecast lookups reduce work on larger histories.
- Removed retired entity implementations while preserving registry migrations
  and live entity IDs. Custom icons now use Home Assistant icon translations.
- Split planning, control transactions, presentation, and coordinator services
  into focused modules with explicit internal contracts.
- Consolidated retained execution history into one migrated audit stream.
- Added real Home Assistant runtime and smoke checks for the minimum supported,
  pinned, and current versions in CI. Validation enforces full statement
  coverage and reports branch coverage separately.

### 🔄 Other changes

- None

## 0.9.18 - 2026-09-02

### 🚧 Breaking changes

- None

### ✨ New features

- When Automatic control is armed and EV control is enabled, Energy Planner now
  stops charger-initiated charging after plug-in. Failed or unconfirmed stops
  retry every 30 seconds through temporarily unavailable feedback, while
  planner-issued and manual Energy Planner starts remain ownership-tracked and
  are not mistaken for unsolicited charging.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.17 - 2026-08-30

### 🚧 Breaking changes

- None

### ✨ New features

- Added opt-in daily daylight EV charging. Complete sunrise-to-sunset forecasts
  are ranked by solar-aware effective cost, with the existing ready-by schedule
  retained when daylight cannot safely meet the target.

### 🐛 Bug fixes

- Mode now reports **Recovery** after Home Assistant startup while automatic
  control is being safely recovered, without turning off the retained Automatic
  control request.
- Planner-owned zone switch/helper changes no longer misclassify causally linked
  climate-entity on/off feedback as a manual override, including synchronized
  zone restoration. Feedback is correlated to the actuator service context, so
  unrelated mode, target, and auxiliary-control changes remain manual overrides.

### 🔧 Improvements

- Added diagnostic **Decision summary**, **Plan health**, **Current load
  forecast**, and **Planning duration** sensors. They expose bounded decision,
  issue, model, and refresh-performance evidence without expanding the primary
  control surface. **Current load forecast** has an explicit home-power icon.
- Added strict mypy coverage for every integration module, typed config-entry
  runtime data throughout, and a pinned Docker/CI type-checking gate. The
  repository quality-scale self-assessment is now Platinum.

### 🔄 Other changes

- None

## 0.9.16 - 2026-08-28

### 🚧 Breaking changes

- None

### ✨ New features

- Added a configurable 0–30 minute household-load outage grace, defaulting to
  10 minutes. A current, quality-approved built-in model can conservatively
  bridge only a known `unknown`/`unavailable` transition inside that window.

### 🐛 Bug fixes

- The main climate rollback target is now checked during discovery, planning,
  preflight, and immediately before execution in every configuration; configured
  zone targets are additionally checked when temperature synchronisation is
  enabled. Missing targets hard-suppress new HVAC takeover while keeping release
  eligible and notify once without blocking independent EV control.
- Weather planning now retrieves Home Assistant's hourly
  `weather.get_forecasts` response, normalises naive timestamps in the Home
  Assistant timezone, and uses a freshness-bounded cache before legacy attribute
  or point fallbacks with their actual source and coverage reported.
- Continuous household-load outage timing now survives unavailable-state
  changes, non-numeric interludes, reloads, and restarts, so the grace cannot be
  restarted without a valid numeric recovery. Missing or non-numeric evidence
  invalidates fallback for the remainder of that continuous outage.
- Sub-five-minute coordinator refreshes no longer replace the HVAC thermal
  learner's eligible anchor, allowing stable five-minute samples to mature.
- Explain availability now requires both the configured AI task entity and the
  `ai_task.generate_data` action. Expired pauses report inactive while retaining
  their historical reason, assets, and expiry.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.15 - 2026-08-28

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Home Assistant startup no longer raises a safe-state restore failure when the
  Enphase profile entity is still loading and Energy Planner has no recorded
  Enphase ownership to restore. Genuine owned-profile restore failures remain
  actionable and retain their recovery evidence.

### 🔧 Improvements

- The Docker Home Assistant smoke test now waits on coordinator work and exits
  when its scenario completes instead of running until the fixed timeout.
- Pull-request CI now selects pytest, quality-scale, and validation jobs from
  the changed paths while retaining the full non-smoke CI set for pushes and
  manual Tests runs.

### 🔄 Other changes

- None

## 0.9.14 - 2026-08-24

### 🚧 Breaking changes

- **Precondition configured zones only** is now **Synchronise configured zone
  temperatures**. Daikin preconditioning always changes the main thermostat
  target; when synchronisation is enabled, it then applies the same target to
  configured zone thermostats. The former main-setpoint-preserving behavior is
  no longer supported.
- Removed the legacy **Minimum EV SOC** and **Maximum EV SOC** settings. EV
  charging now uses the live value of the mapped **Vehicle target SOC entity**
  directly; config-entry migration removes the obsolete stored options.

### ✨ New features

- None

### 🐛 Bug fixes

- Daikin HVAC control now confirms the main target before setting subordinate
  zone temperatures, allowing the device to refresh zone temperature bounds
  derived from the main setpoint. Target changes fail closed before takeover
  when a main or synchronized zone target cannot be captured for rollback.
- Disabling configured-zone temperature synchronisation now leaves climate-zone
  targets unchanged, and a failed synchronized takeover restores the captured
  main mode and target before reporting a successful rollback. When takeover
  starts from off, rollback also restores the active mode Daikin remembered for
  its next turn-on before switching it off again. Unresolved main state is
  retained for a later release retry, while a subsequent manual change to the
  main thermostat durably supersedes that snapshot before release and is left
  untouched across restarts. An originally-off thermostat is always commanded
  back off even if an earlier mode or target restoration step fails, and no new
  HVAC acquisition can clear an unresolved main-state snapshot before recovery.
  Main-target feedback published during a multi-call transaction is ignored
  only when it matches the pending planner or rollback target, so a different
  user setpoint still creates a manual override even while the scheduler guard
  is active. An off-to-active intermediate mode is accepted only during the
  adapter's explicit turn-on phase. The in-flight transaction, release, or
  safe-state recovery then stops restoring the main thermostat, durably
  preserves the user's mode and target, and restores only subordinate zones
  and automations. Unexpected mode transitions follow the same path. Pending
  zone feedback is also matched to the exact commanded or restored target;
  a different user zone target is durably removed from rollback ownership and
  remains untouched while the main thermostat, other zones, and automations
  return to their captured states. Manual supersession is rechecked after
  persistence and confirmation awaits and before automation rollback calls.
- Automatic control now retains a restart-resumable recovery handoff when setup
  or reload encounters a temporary pause that blocks every enabled control area.
  Once the pause clears, healthy validation can restore **Armed / Running**
  without requiring an operator toggle.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.13 - 2026-08-23

### 🚧 Breaking changes

- EV planning now uses the mapped vehicle target-SOC entity as its authoritative
  target. The obsolete fallback target option and `set_ev_target_soc` service
  are removed by config-entry migration. A configured legacy EV must map its
  vehicle target before that migration can complete.

### ✨ New features

- Climate settings now include **Precondition configured zones only**. When
  enabled, tariff preconditioning keeps main Daikin power and mode control but
  applies temperature targets only to configured zone climate entities.
- EV SOC gained per kWh is now calibrated automatically from completed charging
  sessions in Home Assistant Recorder. The configured estimate remains a
  conservative bootstrap value until at least one hour of clean history is
  available, and learned rates include a 10% readiness margin. A learned model
  is used only with the same charging sensor, SOC sensor, and configured charger
  power that produced it.

### 🐛 Bug fixes

- Continuous EV charging now remains committed after charging is observed, so
  tariff forecast revisions cannot split one continuous schedule into repeated
  short start/stop bursts. Configured maximum import prices remain authoritative.
- Stop-only EV plans remain constraint-valid when the current SOC is already
  above the authoritative vehicle target.

### 🔧 Improvements

- Planner refreshes no longer wait for slow device-service feedback. Device
  commands are serialized separately, newer plans replace queued stale work,
  and unload waits for any in-flight command to reach a safe persistence
  boundary.
- Recorder imports and retained planning evidence now use bounded, compacted
  history. EV history is queried in adaptive chunks, forecast and dry-run
  records are bucketed, and Home Assistant Store serialization runs off the
  event loop to reduce planner memory, database, and event-loop load.

### 🔄 Other changes

- None

## 0.9.12 - 2026-08-16

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Zone thermostat target changes now participate in manual-override detection
  without misclassifying changes protected by the configured scheduler guard.

### 🔧 Improvements

- Climate Zones can now include subordinate `climate` entities. Planner HVAC
  actions apply and confirm the main thermostat target on every configured zone
  thermostat while retaining switch/helper takeover and restoration behavior.

### 🔄 Other changes

- None

## 0.9.11 - 2026-08-15

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Manual safety-gate arming now requires the current preflight and reviewed
  production evidence to pass. The Armed entity reports effective command
  authority and exposes stale reviewed evidence as
  `production_evidence_contract_changed` instead of appearing armed while the
  executor rejects every command. Missing or unrecognized plan-health values
  also fail closed during preflight.
- Climate comfort handoff no longer calls the release adapter when Energy
  Planner owns no HVAC state. Release/no-op audit rows no longer consume the
  daily climate command allowance, so repeated replans cannot exhaust the cap
  before a real preconditioning start.
- A missed preconditioning start now uses the remaining contiguous lower-price
  window instead of abandoning the whole lifecycle. Catch-up does not cross
  tariff gaps or continue heating/cooling after the applicable comfort target
  is already reached, and peak-period load is projected from the temperature
  the shortened run can actually achieve.
- Degraded issues and scoped pauses are isolated by control area. An EV-only
  fault or pause no longer prevents an otherwise eligible climate action, while
  unsafe shared inputs and per-device capability/confidence checks still fail
  closed. Scoped pauses retain unaffected authority across restart and status
  reporting, and occupancy availability is scoped to climate control.
- Direct HVAC takeover may recover toward comfort from below the heating range
  or above the cooling range. Opposite-direction commands and targets outside
  the configured comfort bounds remain blocked.

### 🔧 Improvements

- **Current state** and **Next actions** now omit Climate, EV, or Enphase areas
  when their corresponding device-control switch is off. Disabled-area actions
  are also excluded from the Next actions attributes and action count.
- Plan calendar descriptions now group action evidence into short bulleted
  sections and render embedded schedule and forecast timestamps in Home
  Assistant's local timezone instead of exposing raw UTC ISO values.

### 🔄 Other changes

- None

## 0.9.10 - 2026-08-15

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Startup automatic-control recovery now runs as Home Assistant background work,
  preventing its bounded dependency wait from delaying bootstrap or producing a
  setup-timeout warning.
- Persistent notifications raised during startup are now deferred until Home
  Assistant reaches `RUNNING`. Recovered conditions cancel their queued alerts,
  and repeated alerts for the same condition are collapsed to the latest one.
- Startup safety validation now awaits a fresh non-debounced coordinator
  refresh. Unsafe startup recovery retries every 30 seconds, resets progress on
  any unhealthy check, and re-arms after three consecutive healthy checks.
  Whole-system shutdown preserves active ownership and EV capacity reservations;
  integration reload and removal continue to restore them.
- Explicit production-gate arming or disarming now cancels the superseded
  startup recovery and dismisses its stale warning. A failed
  configuration-reload handoff resumes disarmed safety recovery on the
  still-loaded coordinator.

### 🔧 Improvements

- Previously active installations now resume **Automatic control** and
  **Armed** immediately after restart. The ten-minute startup safety grace
  begins only when Home Assistant reaches `RUNNING`; ordinary runtime safety
  gates continue to apply throughout it.
- **Automatic control** now represents retained operator intent, while
  **Armed** remains the authoritative command-permission state. If the startup
  deadline is unsafe, Energy Planner disarms and restores its devices while
  leaving Automatic control on for automatic recovery.

### 🔄 Other changes

- None

## 0.9.9 - 2026-08-15

### 🚧 Breaking changes

- None

### ✨ New features

- Added bounded startup recovery for installations that were actively controlling
  devices before a production-evidence contract transition. Energy Planner waits
  up to ten minutes for required Home Assistant entities and services, retries
  safe-state restoration, and reactivates automatic control only after three
  consecutive non-commanding healthy plans five seconds apart. Recovery never
  overrides an operator stop, a configuration change, or a later runtime outage.

### 🐛 Bug fixes

- Recorder-facing sensor and binary-sensor attributes now use a shared 12 KiB
  byte budget with deterministic compaction, preventing oversized
  `next_actions` decision evidence from exceeding Home Assistant's 16 KiB
  state-attribute limit. Calendar event metadata is byte-bounded as well.
- The Plan calendar now omits actions and EV charging windows for device-control
  areas whose Climate control, EV control, or Enphase control switch is off.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.8 - 2026-08-13

### 🚧 Breaking changes

- None

### ✨ New features

- Added an opt-in **Precondition while away** Climate policy. It permits only
  the tariff preconditioning/coast lifecycle while occupancy is known to be
  away; ordinary HVAC-on commands remain blocked and comfort target bounds are
  still enforced immediately before execution. Moving from planner-owned
  away-off state into preconditioning also respects the configured HVAC
  minimum cycle/rest period.

### 🐛 Bug fixes

- When away preconditioning is enabled but its tariff window starts later, the
  planner now turns unowned HVAC off immediately and keeps the future
  preconditioning lifecycle. Previously the future action could suppress the
  immediate away-off action and leave HVAC running until the window began.
  Candidate selection now accounts for the rest period created by away-off,
  and existing away-off ownership cannot be released merely because the
  temperature reaches a comfort boundary while no tariff window qualifies.
- Forecast confidence is now evaluated by source and subsystem. Optional
  carbon or weather confidence no longer caps the required-source plan score or
  unrelated device actions, while climate actions still enforce weather,
  tariff, and load confidence independently and explain the limiting score. An
  active climate lifecycle is explicitly released if its relevant confidence
  later falls below threshold.
- Away HVAC-on commands must carry a complete, internally marked tariff
  lifecycle before the execution constraint can apply the away-preconditioning
  opt-in; a phase label alone is insufficient. Minimum-cycle continuation also
  requires the action to match the persisted lifecycle mode and timestamps.
  Malformed legacy away-off start evidence falls back to the valid takeover
  timestamp instead of indefinitely restarting the rest window.
- External Climate Manual Override helper changes now use the configured
  manual override duration instead of creating a permanent block. Legacy
  non-expiring helper overrides are bounded on startup and the helper is
  cleared when the timeout expires.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.7 - 2026-08-12

### 🚧 Breaking changes

- None

### ✨ New features

- Added a dedicated **Mode** enum sensor with stable `review` and `active`
  states, exposing the operational mode previously available only as an
  attribute of **Armed**.

### 🐛 Bug fixes

- **Explain** no longer misclassifies a normal absence of a worthwhile and
  thermally feasible climate-preconditioning window as a Climate settings
  fault. Climate recommendations now require specific input evidence.
- The **Load forecast coverage score** sensor now publishes the latest evaluated
  retraining score instead of appearing frozen on a retained model's older
  score. Its attributes distinguish the latest attempt from the active model.
- Device control selectors now turn off unconditionally before attempting a
  single serialized best-effort restore. An unavailable or unconfirmable device
  can retain recovery evidence and create a notification, but it can no longer
  force its control selector back on or permit new start/schedule commands after disable.
  Interrupted EV restores remain eligible only for bounded safe-stop recovery.
- A disconnected EV with inactive charging feedback and a confirmed-off
  persistent charger control is now accepted as safely stopped. Automatic
  safety-stop failures use ten-minute backoff and a maximum of three attempts
  per rolling day instead of repeatedly pressing a momentary Stop control.
  Dedicated persisted retry timestamps prevent unrelated asset pauses or audit
  rotation from erasing those limits.
- Climate takeover now explicitly cancels in-flight climate automation actions,
  confirms thermostat turn-on and mode before sending target temperature, and
  reasserts the full target once when an already-running schedule overwrites
  preconditioning.
- Renamed the guard setting to **Climate Scheduler Guard Timer** and added an
  explanatory field description consistent with the other Climate settings.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.6 - 2026-08-12

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Added a paired climate scheduler guard timer mapping. When the external
  schedule-versus-manual classifier helpers are configured, Energy Planner now
  starts and confirms the timer and scheduler-change boolean before any HVAC
  takeover, climate command, zone command, rollback, or release. Missing or
  unavailable guard state blocks the actuator path so planner activity cannot
  be misclassified as a manual override.

### 🔧 Improvements

- Retired the **Pause control 1 hour** and **Pause control 4 hours** buttons.
  The flexible `ha_energy_planner.pause_control` service remains available for
  automations.
- Retired the duplicate **Keep charger on** switch while preserving **Keep
  charger enabled after target SOC** in EV settings and retaining its stored
  value during upgrade.

### 🔄 Other changes

- None

## 0.9.5 - 2026-08-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Removed the obsolete Ready by, Opportunistic charging, and Opportunistic
  charging price threshold entities during setup now that those controls live
  in EV settings. Existing option values are preserved.
- Renamed **Explain or troubleshoot** to **Explain** and made every button press
  publish a Home Assistant notification, including not-ready and rate-limit
  rejections, immediate pending feedback, and the accepted, rejected, or failed
  result.
- Moved **Climate control**, **EV control**, and **Enphase control** from the
  Configuration grouping into the device's Controls section alongside
  **Automatic control**.
- **Run safety check** now always publishes its result as a Home Assistant
  notification, including an explicit success response when every check passes.
- Replaced the misleading short **Schedule EV charging** calendar entry with
  complete contiguous **EV: Charging window** events derived from allocated
  slots. Each event now shows its actual start, stop, power, and estimated
  energy in Home Assistant's local timezone; no event is created when no
  charging was allocated, and malformed slots cannot break the calendar.
- Prevented momentary EV start/stop oscillation when a charger service times out
  after accepting a command. Energy Planner now waits for delayed charging
  feedback before deciding whether rollback is necessary, so a confirmed late
  start is not immediately followed by Stop charging.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.9.4 - 2026-08-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Household-load conservative bounds now calibrate correlated 15-minute
  residuals as day-level blocks using finite-sample upper quantiles. This keeps
  the existing 90% safety gate while preventing a small number of historical
  days from producing an under-sized uncertainty buffer. The model and forecast
  contracts are version 3 and 4 respectively, so existing models retrain and
  production review evidence is intentionally renewed after upgrade.
- Added a diagnostic Load forecast coverage score sensor with the current
  percentage, required threshold, model status, and combined bypass state.

### 🔧 Improvements

- Consolidated the settings form from thirteen menus into six task-oriented
  sections. EV charging now contains its entity mappings, Ready by,
  Opportunistic charging, opportunistic price threshold, Keep charger on, and
  charging policy in one place; Climate, Enphase, Energy, Planning, and
  Safety/troubleshooting settings are similarly grouped.
- Added a default-off **Bypass safety gates** option. When explicitly enabled,
  it waives the household-load 90% coverage gate, production preflight checks,
  and dry-run evidence checks so Automatic control can arm. Device selection,
  command execution, service errors, and feedback confirmation remain visible
  and enforced.

### 🔄 Other changes

- None

## 0.9.3 - 2026-08-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Upgrades now persistently remove every retired optimizer config alias and
  stored run/action metadata, including entries that have no legacy
  subentries, and dismiss fallback notifications created by older releases.
- Removed the retired optimizer fields from runtime planning models, replay
  contracts, newly serialized actions, and the normative architecture spec.
- Forecast models with recurring clock-time gaps no longer report ready unless
  every production bucket can be resolved within the bounded interpolation
  policy.
- A mapped household-load entity that has not yet been restored during Home
  Assistant startup no longer records a failed training attempt or starts the
  six-hour retry backoff. Energy Planner remains fail-closed and retries on the
  next refresh after the source appears.

### 🔧 Improvements

- Household-load training now accepts local days with at least 80% valid
  cleaned 15-minute buckets. Bounded historical negative readings, excluded EV
  charging, and brief source outages no longer discard an otherwise usable
  day. The model and forecast contracts are version 2 and 3 respectively, so
  existing models retrain and production review evidence is intentionally
  renewed after upgrade.
- Removed HAEO and HAFO support, including optimizer configuration, service
  calls, response parsing, planner dependencies, telemetry, fixtures, and
  validation tooling. Legacy optimizer settings are discarded during migration.
- Preflight readiness continues to require only the individual EV, Climate,
  and Enphase control surfaces that are enabled; configured surfaces may remain
  off without blocking the enabled areas.

### 🔄 Other changes

- None

## 0.9.2 - 2026-08-09

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Reduced the built-in household-load readiness minimum from seven to three
  complete days while retaining two leakage-free validation origins, the
  persistence comparison, and conservative-bound coverage gate. Production
  profiles still require three clean observations per clock bucket. The load
  forecast contract is version 2, so upgrading retrains the model and requires
  fresh review evidence before automatic control can be re-armed.
- Made the existing three-observed-day EV trip-history minimum explicit. Until
  that history is available, EV planning continues to use the configured
  fallback Target SOC.

### 🔄 Other changes

- None

## 0.9.1 - 2026-08-09

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Household-load conservative bounds now protect HAEO-free grid-import checks,
  15-minute profiles are time-weighted into every configured planning interval,
  and live HVAC subtraction normalizes W/kW/MW before clamping at zero. Calendar
  and Next actions evidence is aligned to each action time, and only fully
  observed days satisfy the seven-complete-day readiness gate.
- Conservative load/PV uncertainty now remains part of the grid-import safety
  check when optional HAEO grid evidence is present. Recorder training queries
  adaptive UTC-aligned chunks with a per-entity cardinality limit, exposes retained
  failed-training evidence and source identity, and notifies for model-quality
  failure only after the model has remained unusable for 72 hours.
- Built-in models aged 24–72 hours remain visibly degraded and reduce load
  confidence, but no longer trip the integration-wide unsafe-input command gate;
  learning, stale, and failed models continue to block active commands.
- Recorder power states are normalized using their historical W/kW/MW unit
  attributes, preventing source unit changes from reinterpreting older readings.
- A household-load mapping or forecast-contract change now restores safe state
  and explicitly disarms production control before new dry-run review cycles,
  so the Armed entity cannot remain misleadingly on while commands are blocked.
- Core real-evidence export and Docker smoke validation no longer require an
  external household-load forecast or a configured HAEO service.
- Deterministic EV and Enphase fallback actions are no longer incorrectly
  marked as HAEO-dependent when current HAEO grid evidence was not used. Stale
  HAEO arbitrage evidence is ignored, while genuinely HAEO-derived actions keep
  the existing fail-closed execution gate.
- **Explain or troubleshoot** now requests Home Assistant AI Task structured
  output and keeps rejected results visible across materially equivalent plan
  refreshes instead of silently returning an empty result.

### 🔧 Improvements

- Replaced the required external baseline-load forecast with a built-in,
  deterministic household-load forecast trained from up to 28 days of Home
  Assistant Recorder history. Energy setup now requires a measured whole-home
  power sensor and keeps the external PV forecast. The model exposes expected
  and conservative load evidence through the existing status and calendar
  surfaces, handles weekday/weekend patterns and DST, and fails closed for
  active commands while learning, stale, or failed. HAFO is no longer required;
  HAEO remains optional. Existing measured-load mappings migrate automatically,
  while forecast-only legacy entries require the user to select a real sensor.
- Added individual **Climate control**, **EV control**, and **Enphase control**
  switches. **Automatic control** remains the master arm switch and now respects
  the selected device switches instead of enabling every configured area.
  Turning one device control off restores only that device while the other
  selected areas remain armed. A failed restore leaves the switch on and reports
  an actionable error; enabling an area while armed must pass preflight first.
  The evidence fingerprint now covers configured mappings and policy rather than
  runtime device selection. Existing installations must collect three new review
  plans and re-arm Automatic control once after upgrading.
- Removed the manual EV start/stop buttons, Target SOC number entity, and EV
  connected helper. The fallback Target SOC is now configured in the central
  **EV, battery and grid** section, while live connection state comes only from
  an optionally mapped vehicle or charger entity.
- **Next actions** now summarizes the next state of every configured controlled
  area in its state value, matching the combined **Current state** presentation.

### 🔄 Other changes

- None

## 0.9.0 - 2026-08-08

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Climate planning now continues evaluating forecast price rises when an
  unowned HVAC is at or beyond a comfort boundary. This allows preconditioning
  to be scheduled before the expensive period while preserving the immediate
  safety release when Energy Planner already owns climate control.
- Planned action windows now include an explicit date and use Home Assistant's
  configured local timezone, so tomorrow's preconditioning cannot appear to be
  a current or UTC-timed action.

### 🔧 Improvements

- Replaced repetitive user-facing confidence percentages with categorical data
  quality evidence. **Next actions** and calendar events now identify the weakest
  forecast source, affected entities, available coverage, and corrective action;
  the conservative numeric weight remains internal to safety gates.
- Consolidated the integration into one Energy Planner device containing every
  entity. Removed the Add device/config-subentry UI and moved Energy, Climate,
  Presence, Enphase, AI, and EV mappings into separate sections of the central
  **Configure** page. Existing mappings are migrated into the main config entry.
- Replaced generic AI advice with an on-demand **Explain or troubleshoot**
  button. Automatic background calls and the AI Enabled switch are removed. AI
  output is accepted only when it either says no action is needed or supplies a
  complete user action tied to current planner evidence: the affected entity or
  setting, problem, exact next step, expected benefit, and verification.
- Reduced persistent notifications to problems that normally require user
  action. Routine plan/configuration changes, successful safe-state restores,
  successful preflight checks, and safe HAEO fallback no longer notify. Repeated
  infeasible-EV and restore-failure alerts are deduplicated with stable IDs.
- Replaced the fragmented plan, health, forecast, cost, takeover, per-device
  state, and audit sensors with **Armed**, **Current state**, and **Next actions**.
  Existing registry entries for the retired status entities are removed during
  setup; this is intentionally a clean break without compatibility aliases.
- Added a read-only **Plan** calendar containing the upcoming controlled actions.
  Calendar descriptions and **Next actions** attributes explain the accepted
  decision, reasons, constraints, desired state, data quality, priority order,
  and constrained energy budget used to determine each action.
- Added one **Automatic control** switch that enables configured control areas,
  runs preflight, arms production control, and enters active mode as one guarded
  operation. Turning it off restores safe state and returns to review-only mode.
- Removed the old planner, dry-run, EV-control, climate-control,
  Enphase-control, and AI Enabled switches. **Automatic control** is now the only
  activation switch; obsolete registry entries are removed during setup.


- The combined activation refuses to bypass the existing dry-run evidence,
  current-plan, availability, capability, or pause checks. An early activation
  attempt safely starts review planning and reports healthy-plan progress.

### 🔄 Other changes

- The full Docker validation gate passes with `931` tests and `100%` coverage,
  plus Ruff, quality-scale, replay, schema, history, Home Assistant configuration,
  and Docker smoke checks.

## 0.8.5 - 2026-08-08

### 🚧 Breaking changes

- None

### ✨ New features

- Climate tariff control now follows a persisted precondition, peak-coast, and
  release lifecycle across the configured planning horizon. Heating can
  precondition to the high comfort target and cooling to the low target before
  an expensive period, then coast at the opposite comfort boundary.
- Configured climate zones are enabled during takeover and restored to their
  original states when control is released. An off climate entity is explicitly
  turned on before its operating mode and target are applied.
- Climate plan, timeline, audit, and diagnostics output now expose tariff-period
  boundaries, lifecycle phase, selected mode and targets, controlled zones, and
  thermal-feasibility evidence.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- The manual-override helper is authoritative in both directions. Activating it
  immediately releases HVAC ownership, restores zones, and enables configured
  climate automations without affecting EV or Enphase ownership.
- Comfort-boundary breaches, missing lifecycle evidence, tariff changes, and
  peak completion release climate control safely and prevent repeated takeover
  during the same expensive period.
- Safety releases remain available after production disarm, dry-run enablement,
  degraded input health, climate-control disablement, or action-cap exhaustion.

### 🔄 Other changes

- The full Docker validation gate passes with `921` tests and `100%` coverage,
  plus Ruff, quality-scale, replay, schema, history, Home Assistant configuration,
  and Docker smoke checks.

## 0.8.4 - 2026-08-02

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Native HAEO response and flexible-projection capability gaps no longer raise
  recurring fallback notifications when the current deterministic plan remains
  healthy. The capability evidence remains available in plan diagnostics, and
  genuine HAEO service or solve failures still notify.

### 🔧 Improvements

- None

### 🔄 Other changes

- Ruff, quality-scale validation, Home Assistant configuration validation,
  replay and schema checks, and `859` tests at `100%` coverage passed.
- The Docker smoke test remains blocked by its pre-existing HVAC suppression
  restore assertion, which is unrelated to the notification filtering change.

## 0.8.3 - 2026-08-02

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- EV connector feedback now treats `SUSPENDED_EV` and `SUSPENDED_EVSE` as a
  connected session with no active power delivery. Momentary stop controls are
  not called when this feedback already proves charging is suspended, avoiding
  charger API rejections after the vehicle reaches its target SOC.
- The EV Stop charging button now uses a supported Material Design icon instead
  of rendering with a blank icon in Home Assistant.

### 🔧 Improvements

- None

### 🔄 Other changes

- Full Docker validation: `858 passed`, `100%` across `8,962` statements, plus
  Ruff, replay, schema, history, Home Assistant configuration, and end-to-end
  smoke checks.

## 0.8.2 - 2026-08-01

### 🚧 Breaking changes

- None

### ✨ New features

- Added native EV-device entities for enabling opportunistic charging and
  setting its import-price threshold. Both controls persist their values and
  request an immediate replan.

### 🐛 Bug fixes

- Plan fallback notifications are no longer recreated on every refresh when
  their title, message, and reason codes have not changed. A cleared condition
  can still notify again if it later recurs.
- AI advice remains visible across regenerated plan IDs when the material plan
  is unchanged, reports pending work while a provider call is in flight or
  rate-limited, and retries automatically when the provider-call window opens.
- Cached advice now follows the coordinator's latest-accepted policy, supports
  legacy nested fingerprints, stays hidden when AI advice is disabled, and no
  longer adds regenerated plan IDs to recorder-facing attributes.

### 🔧 Improvements

- Reserved the Options UI for configuration and operating constraints. Settings
  backed by native Home Assistant entities are now omitted from Options while
  retaining their persisted values for upgrade compatibility.
- Enabled opportunistic EV charging before the configured earliest start when
  low-price charging is enabled and the current import price is at or below its
  threshold. Only the current interval bypasses the charging hours; later
  allocations remain inside the configured window and existing safety gates
  continue to apply.

### 🔄 Other changes

- Full Docker validation: `855 passed`, `100%` across `8,942` statements, plus
  Ruff, replay, schema, history, Home Assistant configuration, and end-to-end
  smoke checks.

## 0.8.1 - 2026-07-31

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Energy Planner is classified as a service integration so configured entries
  appear on the main **Settings -> Devices & services -> Integrations** page
  instead of being grouped only with Helpers.

### 🔧 Improvements

- None

### 🔄 Other changes

- Full Docker validation: `837 passed`, `100%` across `8,768` statements, plus
  Ruff, replay, schema, history, Home Assistant configuration, and end-to-end
  smoke checks.

## 0.8.0 - 2026-07-26

### 🚧 Breaking changes

- None

### ✨ New features

- Charging-state confirmation with bounded retries and a fail-closed timeout
  after direct EV start and stop commands.
- Optional external vehicle target-SOC input, a native connected helper, and a
  keep-charger-on policy for vehicle preconditioning after the charge target is
  reached.
- Multiple named Energy Planner entries so each EV has isolated entities,
  history, production arming, execution audit, and persisted planner state.

### 🐛 Bug fixes

- EV starts now persist their provisional grid claim and original actuator
  topology before crossing the Home Assistant service boundary. After an
  interrupted command, active control confirms a recovery stop before allowing
  another start, including when the EV mapping changed during recovery.
- Existing reservation high-watermarks are checked against tightened import
  limits even when only one EV remains active. Shedding claims held by unloaded
  entries are relinquished so a loaded EV can shed controllable load while the
  unloaded entry's uncertain reservation remains protected.
- Ordinary below-target charging no longer inherits preconditioning-only
  control confirmation when keep-on is enabled.
- Preconditioning reserves the configured charger rate in the current grid and
  battery projection instead of presenting as a zero-load action.
- Safe-state restoration of a momentary start-button takeover issues the
  configured stop command when the saved button state cannot be replayed.
- Manual and scheduled starts now honour the native Connected helper when no
  external vehicle connected-state entity is mapped.
- Manual starts now require a usable grid projection, use the shared multi-EV
  capacity reservation, include their own charger load when absent from that
  projection, and preserve a restorable ownership baseline after successful or
  uncertain commands.
- Uncertain EV reservations survive config-entry unload, while each active
  reservation retains only its owner's configured import limit so departed
  entries cannot leave obsolete limits behind.
- Configured vehicle connection entities now fail closed while unavailable,
  and device grouping updates are isolated to the current config entry.
- Safe-state restore now honours charging-confirmation options and accepts a
  confirmed nested safe-stop compensation as a successful recovery.
- Manual EV starts reject stale or unsafe committed grid evidence instead of
  authorizing a command from an obsolete decision context.
- Persisted EV ownership now rehydrates conservative household reservations
  before entries execute after an unclean Home Assistant restart.
- Runtime option changes synchronize active reservation load and import-limit
  metadata before restore or replanning uses the updated configuration.
- Config-entry unload now stops when safe-state restoration fails, retaining
  the live coordinator for retry and diagnostics instead of abandoning state.
- Active EV reservations can increase but no longer shrink from a model-only
  charge-rate option change or a later start/no-op action while the charger may
  still be drawing power.
- Manual EV starts now expire decision evidence with the planning interval;
  manual device failures are persisted, placed into EV control backoff, and
  subsequent manual starts honour both that pause and command cooldown.
- Planner-owned EV power now receives one prioritized, audited safety-stop
  attempt per plan when the vehicle disconnects, EV control is disabled,
  required inputs become unhealthy, or a hard grid-import violation degrades
  an otherwise healthy plan. Reservations and ownership remain held when that
  stop cannot be confirmed.
- Failed config-entry unloads disarm production control without scheduling a
  replan that could issue new commands during teardown recovery.
- Preconditioning keep-on now uses only the persistent charger control, even
  when an optional separate start command is also mapped; options, EV
  reconfiguration, and preflight reject incompatible mappings before execution.
- Config flows reject native or legacy EV charger controls, Daikin,
  climate-automation, and Enphase actuators already controlled by another
  Energy Planner entry.
- Failed confirmation after a momentary start always uses the configured safe
  stop instead of treating restoration of an unrelated already-enabled control
  as a successful rollback.
- Safe-state restoration now persists the control that initiated EV ownership,
  so a successful momentary takeover cannot later skip its configured stop.
- Active EV reservation high-watermarks are persisted across unclean restarts;
  confirmed releases are persisted explicitly and do not rehydrate from stale
  ownership metadata.
- Scheduled EV stops now bypass failure pauses, command cooldowns, and daily
  action caps, matching manual-stop recovery behavior.
- Legacy helper-based EV schedules are consistently treated as charging starts
  for safety gates, household reservations, audit targets, and restoration.
- Separate start switches and input booleans now use the configured safe-stop
  control during restoration and failed-confirmation compensation instead of
  treating the command helper's prior state as proof that charging stopped.
- Separate stop switches now issue a stop command even when their helper state
  already appears off, and successful stops neutralize latched switch-based
  start commands before ownership and grid reservations are released.
- Legacy helper-based charging starts now participate in external-control
  conflict detection instead of overriding a recent third-party stop; conflict
  evidence is now bound to the prior command's direction and entity so the
  planner's own stop cannot block the next charging start.
- EV execution audits record the control actually commanded; conflict detection
  observes available charging feedback for momentary starts, falls back to a
  stateful charger control when feedback is unavailable, and uses the persistent
  control for preconditioning keep-on actions. Normal fully charged and
  disconnected states no longer trigger false external-override conflicts.
- Unavailable or invalid external vehicle targets now use the native target as
  a non-blocking advisory fallback. Preconditioning keep-on cannot energise the
  charger while that fallback is active or when the authoritative target
  exceeds configured SOC bounds.
- Coordinated execution now abandons remaining device commands when an input
  change or teardown makes the source plan obsolete during an earlier command.
- Restoring an already-active charger baseline clears planner stop ownership
  while retaining its load in shared multi-EV household capacity accounting.
- EV safety stops now ignore unrelated input/plan constraints and unavailable
  start controls. An unhealthy refresh with planner-owned EV power synthesizes
  a stop, retries through normal failure backoff, and clears ownership only
  after the stop succeeds.
- Safety-stop command acceptance is now distinct from proven-safe confirmation.
  Disconnected feedback and separate stop-helper state retain EV ownership and
  household capacity until the persistent charger control, meaningful charging
  feedback, or rollback proves the charger safe. A compensating stop that does
  prove the safe state is recorded as successful and releases ownership.
- Confirmed manual EV stops now clear the same persisted charger ownership as
  scheduled safety stops, avoiding a redundant restore after charging is safe.
- Owned automated and manual stops now use the persisted actuator topology, so
  a failed reconfiguration reload cannot stop the replacement charger and then
  discard recovery ownership for the original charger.
- Reservation-only restore failures now retain their provisional actuator
  topology, so every later retry continues targeting the charger that may still
  be active rather than a reconfigured replacement.
- Manual stops now treat a proven-safe compensating stop as successful, while
  an accepted but unconfirmed owned stop fails closed and retains ownership.
- EV ownership now persists the actuator topology that created it, so config
  entry reload after EV reconfiguration restores the original charger instead
  of resolving ownership through the replacement mapping.
- Existing multi-EV reservations that no longer fit the strictest household
  import limit now use one atomic shedding claim so a single planner-owned entry
  takes the confirmed safety-stop path; concurrent evaluations no longer stop
  every EV before the remaining capacity is re-evaluated.
- The integration-created Keep charger on switch now rejects start/stop-only
  mappings instead of bypassing options-flow validation.
- Planner-owned disconnect and recovery stops now run even when automation is
  disabled, dry-run is enabled, or the source plan has aged past its normal
  action window. A connected manual start still honours its one-hour override,
  and expired or malformed bounded overrides are pruned during live refreshes.
- Legacy global storage is migrated and rehydrated for the first actual legacy
  entry before any named multi-EV entry can execute, independent of config-entry
  ordering. Legacy single-button mappings are also rejected by capability
  discovery and manual-start gating because they cannot provide the required
  stop path.
- Manual EV commands, scheduled execution, explicit restoration, and config-entry
  teardown are now serialized. Queued refreshes cannot issue a new command during
  unload, and every planner-owned scheduled stop requires proven-safe completion
  before releasing ownership or household capacity.
- Failed multi-EV shedding claims rotate to another loaded charger while retaining
  the uncertain reservation, and continuous-charging mode returns an explicitly
  infeasible contiguous partial window instead of silently scheduling gaps.
- HVAC automation suppression and Enphase profile changes now use transactional
  compensation. Failed rollbacks retain only the unresolved baseline ownership so
  restore-safe-state can retry it after service or confirmation failures.
- Flexible HAEO responses must provide their own continuous grid evidence and now
  carry per-slot provenance, preventing both inherited-baseline acceptance and
  double-counting projected EV/HVAC load in limits and cost estimates.
- Store writes use serialized mutation generations, so transient or concurrent
  save failures remain retryable. Recorder import timestamps also survive live EV
  events and successful empty imports, avoiding repeated 30-day history scans.
- External ready-by and secondary-PV changes now trigger replanning, arbitrary
  configured planning intervals share one epoch cadence, and expired manual HVAC
  helpers are cleared with retryable ownership evidence.
- Advisory AI configuration no longer blocks production preflight, non-finite or
  boolean AI numerics are rejected, Enphase discovery honours custom control
  services, takeover diagnostics include reservation-only recovery, and system
  health aggregates multiple entries deterministically.
- Release metadata validation now agrees with multi-entry support and the
  manifest and package versions are aligned at 0.8.0.

### 🔧 Improvements

- Integration services accept `config_entry_id`; it is required when more than
  one Energy Planner entry is loaded.
- Initial setup now asks for an instance name and rejects duplicate names.
- The first upgraded entry imports the legacy unscoped store into its new
  entry-scoped store once, marks the legacy source as consumed, and never
  offers that source to newly named entries.
- Failed EV charging confirmation now issues an immediate compensating restore
  or safe-stop command and retains ownership evidence when compensation cannot
  be completed.
- Connected-helper state is treated as runtime evidence, so plugging or
  unplugging does not invalidate an otherwise current production arming record.
- Preconditioning keep-on confirms the stateful charger control rather than
  requiring active charging feedback, and per-entry notifications no longer
  overwrite or dismiss alerts from another EV planner.
- Active EV entries share an atomic household grid-capacity reservation, with
  reservations retained until stop or safe-state restoration is confirmed.
  Observed disconnection now requests that confirmed stop instead of releasing
  capacity while a persistent charger control may remain enabled.

### 🔄 Other changes

- Full Docker validation: `823 passed`, `100%` across `8,708` statements, plus
  Ruff, replay, schema, history, Home Assistant configuration, and end-to-end
  smoke checks.

## 0.7.0 - 2026-07-17

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Safe-state restoration retains ownership for each asset until its restore is
  confirmed, and entering disabled or dry-run mode restores planner takeovers.
- Manual HVAC detection now includes control-attribute changes without treating
  the planner's own in-flight setpoint changes as manual overrides.

### 🔧 Improvements

- Config-entry and subentry mapping changes now rebuild runtime listeners and
  entities, while failed platform unloads leave the coordinator operational.
- The manifest and quality evidence now describe Energy Planner as a
  single-entry calculated helper with a defensible Gold quality target.
- Explicit services and control buttons now raise translated Home Assistant
  errors when no runtime is loaded or a requested device action fails.

### 🔄 Other changes

- Full Docker validation: `683 passed`, `100%` across `7,672` statements, plus
  Ruff, replay, schema, history, Home Assistant configuration, and end-to-end
  smoke checks.

## 0.6.1 - 2026-07-17

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Dry-run comparison sensor attributes now publish compact recorder-safe
  summaries instead of repeating nested execution evidence that could exceed
  Home Assistant's 16,384-byte state-attribute limit.

### 🔧 Improvements

- None

### 🔄 Other changes

- Full Docker validation: `663 passed`, `100%` across `7,548` statements, plus
  replay, schema, history, Home Assistant configuration, and end-to-end smoke
  checks.

## 0.6.0 - 2026-07-15

### 🚧 Breaking changes

- None

### ✨ New features

- Native EV smart charging, removing the requirement to install the separate EV Smart Charging integration.
- Direct charger switch or separate start/stop control, native Target SOC and Ready by entities, and manual Start charging/Stop charging buttons.
- Continuous least-cost charging windows by default, optional interval scheduling, earliest-start limits, maximum import-price filtering, low-price immediate charging, and minimum-SOC immediate recovery.
- A persistent `ha_energy_planner.set_ev_target_soc` service alongside the now-persistent ready-by service.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- EV schedule actions now decide whether the charger must be on in the current planning interval; they no longer delegate schedule execution to an external integration.
- No-op charger decisions are audited as skipped and do not consume daily command caps or command cooldowns.
- New EV configurations expose direct charger controls only. Existing `ev_smart_charging_*` controls and helper-backed entries remain readable for migration compatibility.

### 🔄 Other changes

- Full Docker validation: `662 passed`, `100%` across `7,536` statements, plus replay, schema, history,
  Home Assistant configuration, and end-to-end smoke checks.

## 0.5.2 - 2026-07-12

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- The AI-provider privacy notice is logged at informational level instead of surfacing as a Home Assistant warning.
- The plan-fallback notification toggle now uses the same heading-and-description style as the surrounding safety controls.

### 🔄 Other changes

- None

## 0.5.1 - 2026-07-12

### 🚧 Breaking changes

- None

### ✨ New features

- An **AI and safety** option to disable and dismiss recurring unsafe-input, grid-limit, and HAEO fallback notifications without weakening fail-closed behavior.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.5.0 - 2026-07-12

### 🚧 Breaking changes

- Existing configured planning horizons are preserved; review horizons above 12 hours against the actual Amber coverage available at your site.
- Configure the optional secondary PV entity only when it exposes timezone-aware timestamps. Solcast tomorrow data can then extend the today forecast safely.
- Production evidence is tied to the mapped control surfaces and decision policy. Relevant configuration changes require new healthy dry-run evidence before active commands resume.
- Legacy thermal and forecast-calibration statistics are migrated or reset before they can influence planning.
- AI provider integrations may log prompts independently; review provider logging settings before enabling advisory features.

### ✨ New features

- Optional second PV forecast input with timestamp-safe Today/Tomorrow stitching.
- Per-input forecast coverage diagnostics and bounded conservative baseline-load leading-gap fill.
- Refresh-trigger, phase-timing, retention, HAEO-evidence, and usable-horizon diagnostics.
- Versioned thermal learning, production evidence contracts, fresh-plan activation checks, and shared fail-closed pause parsing.

### 🐛 Bug fixes

- Dry-run actions are recorded as skipped instead of rejected, while repeated dry-run evidence is coalesced without hiding real command attempts.
- HAEO is ready only when response-capable services return continuous import and export evidence across enough solve slots.
- Planner-owned device feedback is suppressed only when a successful command matches the observed state.
- Stale AI results, stale plans, active pauses, changed control contracts, and missing or malformed production state now fail closed.
- Corrupt thermal, calibration, retention, pause, boolean, and evidence-counter state is reset, filtered, or blocked safely.

### 🔧 Improvements

- The recommended default planning horizon is now 12 hours. Continuous forecast coverage is healthy at 12 hours, degraded from 8 to under 12 hours, and unsafe below 8 hours.
- Required point-only inputs no longer masquerade as full forecasts; secondary PV stitching requires timezone-aware timestamps and does not calibrate slots without primary-source provenance.
- Replanning uses an explicit decision-input allowlist, one-minute non-manual floor, coalescing, and stable input fingerprints.
- AI advice runs after plan commit as a cancellable single-flight task and is published only for the current safe plan.
- Thermal learning uses explicit HVAC mode/power evidence, minimum sample spacing, plausible-rate gates, and bounded robust medians.
- Forecast calibration and retained planner evidence use bounded, migration-safe, time-aware storage.

### 🔄 Other changes

- Dockerized pytest: `647 passed`
- Coverage: `100%` across `7,314` statements
- Replay, live-schema, real-history, quality-scale, Home Assistant `check_config`, and Docker smoke validation

## 0.4.0 - 2026-07-12

### 🚧 Breaking changes

- None

### ✨ New features

- Optional grid carbon-intensity forecasts with carbon-aware EV slot allocation and action scoring.
- Conservative PV lower bounds and load upper bounds learned independently per forecast lead time.
- Refresh, HAEO latency/cache/capability, calibration, uncertainty, and cost-horizon telemetry.

### 🐛 Bug fixes

- Carbon priority no longer contributes an unconditional zero score.
- Solar-flexibility and battery-safety decisions now use conservative learned forecast bounds while cost estimates retain expected values.

### 🔧 Improvements

- EV ready-by deadlines now use the Home Assistant timezone, handle DST gaps/rollovers, and preserve an absolute UTC deadline.
- HVAC lookahead and preconditioning windows now use elapsed time instead of assuming five-minute slots.
- Forecast training retains dense near-term evidence and sparse samples across the full configured horizon.
- HAEO calls detect response/flexible-load capabilities, skip unsupported second passes, cache equivalent short-lived solves, and fail closed on ambiguous native config entries.
- Production preflight now requires only configured and enabled control areas, allowing safe partial installations.
- Monetary forecasts use Home Assistant's configured currency and expose the actual priced horizon.

### 🔄 Other changes

- None

## 0.3.0 - 2026-07-12

### 🚧 Breaking changes

- To enable forecast calibration, configure separate **Observed PV power** and **Observed baseline load power** sensors in the Energy subentry. Do not select the forecast sensors themselves.
- Existing pre-0.3 calibration state is ignored until the new timestamped per-lead model has enough holdout-validated evidence.
- Required forecast sources should cover the complete planning horizon; incomplete horizons now mark planning inputs unsafe.

### ✨ New features

- Optional measured PV and household-load power inputs for time-aligned forecast calibration.
- Independent 30-minute lead-time calibration models with robust median fitting and later holdout validation.
- Rolling-origin PV/load forecast accuracy validation with MAE and RMSE by near, day, and long horizon.
- Persistence-baseline gates for exported real forecast evidence.

### 🐛 Bug fixes

- Prevented forecast calibration from treating forecast entity states as measured ground truth.
- Prevented overdue forecasts from being paired with one current observation after downtime.
- Prevented correlated refresh snapshots and near-term bias from leaking calibration into unvalidated day-ahead slots.
- Prevented partial HAEO grid-flow evidence from suppressing fallback cost calculation.
- Prevented timestamp gaps inside a forecast from being silently forward-filled.

### 🔧 Improvements

- Successful flexible-load HAEO results now regenerate the final plan instead of only updating stored evidence.
- Forecast confidence now accounts for actual horizon coverage.
- Required forecasts with missing or internally gapped coverage fail closed instead of repeating the last value.
- Estimated daily cost now uses HAEO grid flows where complete and battery charge/discharge evidence otherwise.
- Forecast attribute changes, including canonical camelCase variants, trigger replanning without reacting to unrelated metadata churn.

### 🔄 Other changes

- Dockerized pytest: `519 passed`
- Coverage: `100%` across `6,188` statements
- Replay, live-schema, rolling forecast-accuracy, Home Assistant `check_config`, quality-scale, and Docker smoke validation

## 0.2.1 - 2026-07-07

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Removed duplicated device names from AI, EV, Climate, and Enphase switch labels.
- Added a one-time entity registry cleanup for duplicated entity IDs generated by earlier labels.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## 0.2.0 - 2026-07-06

### 🚧 Breaking changes

- Review the new **EV, battery, and grid** policy options after upgrade:
  - usable battery capacity
  - battery round-trip efficiency
  - maximum battery charge power
  - maximum battery discharge power
- Review the new **Data health** confidence thresholds. The defaults are intentionally conservative.
- Check the new Decision, Decision audit, Rejected actions, and Upcoming timeline entities before arming production control.
- Run preflight and allow several healthy dry-run cycles before enabling active device control.

### ✨ New features

- Marginal-value planning evidence across EV, climate, Enphase, solar surplus, battery reserve, and tariff value.
- Weighted device priority scoring based on the configured planning priority order.
- Battery modelling options for usable capacity, round-trip efficiency, maximum charge power, and maximum discharge power.
- Capacity- and efficiency-aware Enphase profile decisions.
- Solar-aware EV charging allocation using effective cost across surplus solar and grid import.
- Climate thermal-shift planning with comfort coasting, active heat/cool learning, and estimated preconditioning windows.
- Subsystem confidence reporting for tariff, solar, load, climate, EV, and Enphase planning.
- Per-subsystem confidence thresholds that can block low-confidence device decisions.
- Decision audit, rejected actions, upcoming timeline, and per-device Decision sensors.
- Action backoff when a device command fails.
- Conflict detection when recent planner-owned EV or Enphase state appears to have been changed externally.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Enphase decisions no longer rely on simple tariff spread alone. Battery and solar value now need enough usable capacity and configured savings value.
- EV charging plans prefer lower effective-cost windows and include solar/grid split details.
- Plan attributes use more plain-English summaries for accepted and rejected decisions.
- The production safety model now records clearer reasons when control is paused by failures or conflicts.

### 🔄 Other changes

- `ruff check custom_components/ha_energy_planner tests`
- Dockerized pytest and coverage: `492 passed`, `100%` coverage
- Translation JSON validation
