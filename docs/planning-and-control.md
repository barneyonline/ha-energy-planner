# Planning and control details

Local-first energy planning for Home Assistant, coordinating tariffs, solar, household load, batteries, EV charging, climate comfort and Enphase controls.

Energy Planner reads existing Home Assistant entities and calls their integration actions. It does not connect directly to vendor clouds or replace the integrations that supply device data and controls.

[Back to the README](../README.md) · [Setup and configuration](https://github.com/barneyonline/ha-energy-planner/wiki/Hub-and-Input-Setup) · [Safety and production](https://github.com/barneyonline/ha-energy-planner/wiki/Safety-and-Production)

## Supported control areas

- EV charging through a stateful charger switch, with vehicle profiles for cars sharing one charger.
- Climate preconditioning through a main thermostat, configured zones and automations.
- Enphase operating profiles and independent Export Limit control, where supported by the upstream integration.

## Feature reference

- Optional [Enphase battery export recommendations](battery-export.md) in Review and Automatic control.
- Tariff-aware EV scheduling with ready-by, target SOC, solar, battery-reserve and grid constraints.
- Climate preconditioning with room comfort protection, learned heating/cooling rates and guarded restoration.
- A read-only **Climate control active** binary sensor for coordinating other HVAC automations; see [automation guards](climate-decisions.md#coordinating-other-automations).
- Recorder-trained household-load forecasts and fail-closed checks for missing or stale inputs.
- Current state, next actions, a plan calendar with confirmed history and redacted diagnostics.
- Review mode, per-area controls and guarded Automatic control, with Armed showing actual command authority.
- Optional on-demand AI Task explanations that remain advisory.
- Optional [AI decision source](ai-decision-mode.md) for Review and Automatic control.

**Current state** includes the temperature unit reported by Home Assistant
alongside live climate readings and setpoints. When the thermostat reports a
non-Celsius unit, the summary uses the live reading and its unit. The **Climate
control active** indicator continues receiving ownership updates if its entity
ID is renamed in the entity registry.

## Load forecast publication

**Current load forecast** keeps the committed plan's value and model evidence visible while the next refresh saves its replacement. The new plan and its forecast appear together, avoiding brief unknown-state pulses in Recorder. Missing or invalid forecast evidence remains explicit; refresh failures and stale-plan safety checks retain their normal behavior.

## Vehicle suspension

EV charging waits when the vehicle reports `SUSPENDED_EV` / `SuspendedEV`, including after a planner stop or restart. This does not prove the SOC target was reached. Cached charging reports from before a recorded refusal do not reset the wait. See [vehicle suspension and retry rules](ev-scheduling.md#vehicle-suspension-and-waiting).

## Pauses and recovery

Pausing one area leaves other pauses in place. Each area keeps its own expiry
and reason through a restart. A shorter pause or a device retry delay cannot
shorten an existing hold. Resuming one area during a site-wide pause leaves
the other areas paused. An EV safety stop has its own retry delay.

When climate confidence drops, the planner can still restore settings it owns.
Manual intervention continues to take precedence. A changed Enphase profile
selection also takes precedence over automatic rollback. If the selector still
shows the original value after a timeout, recovery waits for a new observation
before treating the original setting as confirmed. A later report attributed
to a user takes precedence even if it matches the planner's requested profile.

## Tariff boundaries and preconditioning timing

The planner checks EV and climate actions at their actual boundaries, even
inside a longer planning interval. Turning preconditioning off retires pending
work and keeps the learned model. If preparation never started, its coast
period cannot trigger a late start for that cycle. If the window closes
between Daikin commands, the planner restores the zones and automations
it already changed.

For energy forecasts, a planning slot needs data throughout the interval.
The planner weights each bucket by the time it covers. A gap leaves the
slot unavailable, even when a valid reading covers its first few minutes.

The next export setting shows the first planned change or a hold when there
is no change. Estimated export credit reflects the confirmed limit until a
cooldown ends and the eligible setting for the rest of the interval.
An unresolved restoration cannot earn projected credit after the cooldown. Solar
that cannot be exported can still supply the household or charge the battery.


Tariff plans retain the provider's UTC boundaries across refreshes, including partial current intervals. Climate calendar entries show planned preconditioning and coast phases; command deadlines appear in their details. Base preconditioning lead accepts 0–360 minutes (default 90); a four-hour fallback uses base 240 and a learned maximum of at least 240. Raising the learned maximum alone does not extend the fallback. Zero base lead disables preconditioning. Finishing temperatures remain unknown until the relevant heating or cooling rate is ready. HVAC timing and room-feedback edits preserve unrelated controls; changing actuators or global safety settings retains guarded restoration.

## Preconditioning demand and mode

**Preconditioning mode** separately permits Automatic, Cooling only or Heating only.
Cooling only keeps the configured room goal and equipment compensation while
preventing planner heating acquisition in both planning paths and at execution.
In every mode, mapped-room fallback requires a measured comfort breach or a
qualified indoor trend predicting a breach by peak start. For a predicted breach, the
peak forecast must be warmer than the room for cooling or colder for heating.
Either current or forecast outdoor temperature must also cross the relevant
comfort limit. A missing forecast or repeated current reading blocks
trend-based starts. A measured breach still counts.
While climate control is enabled, changes to mapped room temperatures and
comfort limits invalidate queued plans before the debounced refresh, even
below the general percentage threshold.
Cold weather alone cannot justify heating comfortable rooms. Outdoor temperatures
do not supply a fabricated indoor drift rate or coast prediction. Conflicting room needs remain with normal comfort controls. Original
state restoration and safe stops are still allowed. Zones with only humidity,
presence or comfort mappings retain Daikin temperature feedback. Diagnostics prioritise safety
blockers over no-demand explanations. See [climate decisions](climate-decisions.md) and the
[26 October decision assessment](hvac-demand-assessment-2026-10-26.md).

## Pending windows and confirmed execution

Future preconditioning windows stay pending when a tariff tail changes. Rescheduling updates the pending window; cancellation removes it. Neither is reported as a missed execution before the episode starts. Refresh also clears older replacement reports demonstrably recorded before their saved episode start, without claiming that preparation ran. Saved attempts at or after the start, or with unknown timing, remain preserved even when a planning snapshot predates them. Matching provisional ownership retains history until its command outcome arrives and remains unconfirmed throughout that wait. Attempt history survives rollback and reload before that outcome is saved.

Missed-preconditioning diagnostics reconcile a changed tariff tail with confirmed execution of the same preparation episode. Matching requires the same configuration, mode, target, peak and preparation deadline. Confirmed evidence retains its original execution time and window across overlapping replacements whose regenerated starts differ; a replacement plan alone does not prove success. Older history or coasting ownership without this correlation evidence retains strict lifecycle matching.

## Independent room completion and equipment compensation

Independent room completion is available for explicitly paired switch zones with fresh room sensors, confirmed actuator states and installer-verified minimum-airflow combinations. A completed room pauses while remaining rooms prepare; reopening requires a 0.3°C temperature margin and ten minutes paused. The shared head stops with an airflow path retained when preparation completes. Unsupported installations keep the existing shared-unit handoff. See [zone topology and airflow requirements](climate-decisions.md#independent-zone-completion) before enabling this optional control.

Configure → **Climate rooms and airflow** optionally offsets each physical zone's cooling equipment setpoint by −2 to 0°C, default 0. For a 21°C room goal, Main −2 commands Main equipment and the shared head to 19°C while Bedrooms 0 remains at 21°C. Room completion still uses 21°C; heating and household comfort helpers are unchanged. Each paired room has one offset. Independent airflow proof and fresh room feedback remain required, and incompatible live mode, range or step feedback blocks control. This compensation is a configurable trial, not a guarantee of room temperature or savings. See [equipment compensation](climate-decisions.md#cooling-equipment-compensation). Calendar preparation titles retain the room goal; action descriptions state the shared equipment target separately. Cooling target limits are checked after the requested mode is confirmed.

## HVAC cycle and rest intervals

The configured HVAC minimum cycle/rest interval survives completed restoration and reload. A confirmed planner stop starts a fresh rest period before automatic restart or direction changes, including a new tariff lifecycle. The first observed mode report sets the boundary, which survives attribute-only polls. When observed feedback replaces an identical optimistic mode, the interval starts from the observed update. If Planner reloads before confirming a mode write and has missed the transition, it uses the timestamp of the observed snapshot available to it. The mode timestamp alone may date an earlier optimistic report. Planning and the service boundary enforce the interval; target-only and zone-only continuations do not restart it. Safe stops, original-state restoration and manual handoff remain immediate. Unconfirmed mode commands block automatic starts until fresh feedback matches the requested mode or restoration confirms an explicit compensating mode command. An unchanged baseline or readback deadline alone cannot retire an uncertain write. Confirmed compensation reserves a conservative rest even when its baseline was already displayed. A persisted confirmation for the exact head command retires its older readback lease without repeating compensation or extending rest. Commands cancelled before dispatch do not create a rest period. Blocked fallback candidates release their projected HVAC load before EV scheduling.

## Availability and manual overrides

Loss or recovery of observed head or zone feedback triggers a health refresh. Repeated optimistic polls leave availability unchanged. Availability recovery alone leaves overrides unchanged, even when recovered settings differ across the gap. Diagnostics record these events as `availability_feedback`. Automatic control requires observed feedback. Devices such as Daikin Infrared can report the last command they transmitted as assumed state. Planner refuses writes to an assumed-state target or a zone that depends on an assumed head. It keeps outstanding restoration settings until it can verify them. Assumed feedback cannot settle a pending HVAC cycle or prove that a paused zone stayed closed. An AirBase restoration keeps its attempt available when assumed feedback blocks every actuator write.

A concrete change with a fresh user context immediately supersedes pending Planner work even when Home Assistant publishes the user's requested setting as assumed. Planner compares missing controls with the last observed settings during the outage. This records `manual_optimistic`. Repeated reports with an already handled context and unattributed recovery keep the existing override. During the first refresh, Planner captures manual edits for owned equipment and saves the superseded settings together before release or setup cleanup. During other telemetry gaps, an attributed change between concrete control values or an explicit manual-override helper or service request remains authoritative. When observed feedback returns, a fresh user context and a setting change from the last observed state also take priority, including during pending commands. This records `manual_recovery`.

A head-only shutdown can proceed with observed head feedback when an unused zone is assumed. The zone still appears in input diagnostics. During a committed away shutdown, assumed feedback from an unowned zone leaves the head Off.

## Disabled-zone mode recall

During HVAC release, a disabled Daikin zone can stay off while recalling a different numeric target after the planner restores the head’s heating/cooling mode. The planner recognizes this only within 120 seconds of the issued restoration command, with captured off-zone settings and matching current head/zone feedback. Explicit user or automation contexts, conflicting changes and later commands remain authoritative, including when a later command fails. Recognition never changes saved restoration targets or renews on refresh; it does not establish physical control or energy savings.

## Thermal learning and partial-zone timing

Thermal learning retains bounded evidence through normal zone cycles and reloads. Transitions and assumed actuator feedback break observation windows while preserving accepted history. Each airflow/equipment regime uses its own qualifying evidence. Future preparation can select retained evidence for the exact proposed sensor, controller, topology, open subset and equipment targets while the head is idle. Unknown or incompatible candidate evidence uses the configured lead; older opaque windows remain retained but need new structured observations before qualifying a future regime. Sensor changes invalidate the affected source; shared controller/topology changes invalidate the affected shared evidence.

For a matching partial-zone candidate, only rooms whose dampers will open need qualified active rates. Closed rooms contribute no active preparation time; their finishing temperatures remain unknown, separately from active-rate readiness. Unknown or blocked airflow intent still uses fallback timing.

## Economic degradation guard

Independent room control preserves the economic degradation guard: away-off ownership cannot start a new fallback cycle after economic control has activated. Existing tariff cycles can finish; explicit Legacy policy keeps its fallback behavior.

## Immutable restoration baselines

Unfinished room targets retain their paired actuator baselines through deferred recovery and reloads. Recovery under a manually controlled head waits for compatible room bounds before reopening a zone. Synchronized zone takeover now requires visible original targets and a matching active original head mode; hidden off-state targets and unproven mode changes are rejected before device writes. Later refreshes cannot adopt newly exposed mode memories as original settings. Incompatible targets after confirmed shutdown retain ownership and expose an operator recovery blocker without waking the head. See [HVAC restoration recovery](hvac-restoration-recovery.md) for the conservative acquisition limitation and a bounded manual handoff for legacy pending records.

## EV economics and interval evidence

EV daylight and continuous charging, PV calibration lead times and climate observation comparisons also use actual interval boundaries.
Daylight preference never authorises a higher-cost charging candidate when a cheaper schedule meets the same readiness requirements. After safety, readiness and dwell checks, estimated cost takes precedence; daylight breaks economic ties. Forecast solar is valued at its export opportunity cost rather than treated as free energy.
Preliminary cost estimates preserve daylight options until physical capacity and readiness-buffer checks establish whether cheaper overnight charging can actually meet the same requirements.
Combined daylight and overnight charging explanations describe the capacity, readiness and cost checks without claiming that validation leaves the estimated cost unchanged.
Forecast confidence measures covered time, and confirmed climate activity keeps its identity when calendar labels change.
Coverage thresholds retain exact elapsed durations when tariff timestamps differ by seconds.

## UI configuration

Energy Planner is configured through the UI; a `ha_energy_planner:` entry in `configuration.yaml` is unsupported.

Leave **Maximum import price** or **Opportunistic charging price threshold** blank to disable that rule. Zero is a valid price. A maximum price reveals the price policy. **Departure priority** also reveals the emergency price and budget. Hidden departure settings retain their saved values.

**Planner settings** contains the energy and equipment mappings and everyday planning preferences. Select up to two PV forecast sources in order, with **Forecast Today** first and **Forecast Tomorrow** second for Solcast. **Dedicated vehicle** holds the SOC, target SOC and ready-by time for a dedicated charger. Shared chargers use their tracked vehicle profiles. **Set EV ready by** saves the new time in the selected vehicle profile or in the dedicated charger settings. If a dedicated charger has a legacy ready-by helper, Planner also attempts to update that helper and continues to read the deadline from it.

When mapping an Enphase profile selector, Planner reads the offered profiles. Confirm each role when a label is ambiguous. **Advanced settings** can adjust profile roles on an existing mapping. Export Limit uses its own mapping and preflight.

**Advanced settings** contains device action budgets and applicable equipment overrides. Existing non-default tuning for planner timing, freshness, confidence, and cost thresholds carries forward and remains editable. **Automatic control** runs preflight and arms eligible equipment. A planner that previously used the safety bypass returns to Review on upgrade. The Mode and Recovery sensors show remaining blockers and outstanding restoration.

## Startup and Force Active

Turn on **Automatic control** once. Each selected area resumes when its required inputs and a fresh safe plan are ready. A valid reading already present at startup counts. If an area is blocked, **Mode** shows **Recovering** or **Active (Partial)**. Check **Recovery** for pending areas, affected entities, AI schedule status and elapsed time. Planner retries on input changes and every 30 seconds. It warns after 30 minutes and keeps trying.

Press **Force Active** under **Configuration** to request immediate activation. This also turns on **Automatic control**. Eligible areas can use a shorter usable forecast and bypass confidence thresholds, Recorder history availability, EV scheduling dwell and Enphase profile hold. Manual overrides, fresh required inputs, a valid AI schedule in AI mode, electrical and equipment limits, command rate limits and device confirmations still apply.

**Mode** shows when control is forced. Each area returns to normal checks as soon as it qualifies. Turn **Automatic control** off to cancel. A restart, reload or planning configuration change clears the override.

## Compatibility

- Home Assistant **2026.12.0** or newer, using Python **3.14+**.
- Normal energy planning requires tariff and external PV forecasts, measured household consumption with Recorder history, and battery SOC. Each control area needs its mapped controls and feedback.
- Export-only operation has narrower input requirements; see [Enphase Export Limit](https://github.com/barneyonline/ha-energy-planner/wiki/Enphase-Export-Limit).
- Export Limit setting changes, including restoration, are separated by at least five minutes after Planner first observes fresh matching readback. Dispatch attempts are reserved durably by upstream control identity; delayed or uncertain feedback cannot authorize repeated writes. Stricter command intervals still apply. Deadlines crossed during input collection trigger an immediate fresh replan. Clock repair preserves restoration event identity. Projected grid export and costs use fresh confirmed limits during the hold, with raw solar production retained. Diagnostics, next actions and calendar previews show deferral and the next eligible time. See [export change timing](export-limit-timing.md).
- Export Limit accepts Amber's declared 30-minute intervals with first-second starts as contiguous half-hour windows. Other malformed intervals, gaps and overlaps still block control.
- The load model needs at least three qualifying history days and must pass validation before forecast-dependent commands are allowed.
- No third-party Python dependencies or separate vendor credentials are required. A configured AI provider may run remotely.


A new amp-based EV limit requires confirmation of the conservative upper voltage
and number of charging phases before the mapping can be saved. Use the verified
vehicle charging limit in the vehicle editor when the vehicle always draws less
than the shared charger's rating.

### EV power feedback at startup

After a confirmed start from idle with valid power feedback, a connected EV
reporting charging can wait up to five minutes from the first start command for
temporarily missing charger power. Planner retains the capacity reservation
and blocks further automatic power commands while waiting. A shorter charging
allocation still ends on time. At expiry Planner checks the meter again and
requests a stop if the reading is still unusable. Other safety checks continue
throughout. A recovered reading ends the grace period. Reloading or restarting
does not grant a new window.

### Enphase session current

A new Enphase session can start at the charger default even when Charging Amps
shows a lower value. For mapped amp control Planner reserves the physical
maximum using the configured voltage and phase count. The lower planning limit
does not prove the charger will start at that limit. If there is insufficient
headroom the command cannot proceed.

Planner checks the same charger's Current Amps sensor, slider and power meter.
The session sensor can reflect a fallback. Only corroborating positive power
can reduce the startup reservation. A new session reporting excessive current
can receive one guarded downward correction, subject to the Green adjustment
budget when applicable. Enphase handles the restart. Planner does not send
a second start. An unverified correction requires a safe stop. A lower session
limit is never automatically raised by this correction.

Tracked pending starts and current changes have a 90-second confirmation
window, bounded by the applicable lease. The separate five-minute meter grace
cannot excuse excessive draw or an unconfirmed session limit. Green mode
preserves the existing allocation while awaiting missing startup power,
without using the gap to authorize new charging.

For an immediate local Green start, verified solar export at full battery caps the forecast throughout the initial hold and confirmation allowances. Each interval still needs an affordable price and sufficient forecast generation after household load, battery absorption and other reservations. The allowance expires at the startup boundary and does not extend sensor freshness or signed schedules.

For a Green start independent of export control, a matching current receipt preserves a single recorded export reconciliation before or during the write. A periodic check of export readiness alone can run during that write. A tariff change, a mixed recovery check or any other unaccounted input change still cancels dispatch. Plans requiring an export projection retain their export gate.

A verified Green session-current acknowledgement queues its own refresh after the command transaction. Other plan inputs continue to invalidate dispatch immediately. Export reconciliation already in progress retains its existing veto.

A local Green solar-wait decision captured during startup is rechecked after command serialization. Only a recent wait predating a matching confirmed current hold with verified surplus and a live lease is discarded. The executor still evaluates owned safety stops against the original context and the coordinator requests an immediate fresh plan. This never extends a lease or authorizes a start.

Green waits identify the first interval with the lowest available power across the required window, relative to plan creation. Instantaneous export cannot cover a later forecast shortfall.

During a manual Green hold, Planner accepts a changed session ceiling only after the live slider, independent session current, positive meter reading and shared capacity agree. An unchanged running session can renew at its confirmed limit. Planner rechecks this evidence at dispatch. Starts, restarts and uncertain sessions still require headroom for the physical maximum.

For immediate local Shared charging with a partially charged battery absorbing solar, synchronized non-importing grid and household meters can support a 50% target based on the smaller of expected and observed surplus. Each interval still caps the EV at lower-bound PV less upper-bound household demand, HVAC and other EV commitments. If demand rises within those bounds the battery may receive less than half. The allowance expires at the startup boundary. It never extends a lease or changes signed provider windows.
