# AI decision mode

Select **AI** under **Decision source** to use scheduled AI planning. By default it uses the Home Assistant **AI Task provider** configured for on-demand **Explain**. Choose a **Separate scheduled planning provider** to use a different AI Task entity or to run scheduled planning with Explain unconfigured. Entries without a saved decision source use deterministic planning. Upgrades preserve an existing decision source and provider selection.

In Review, the calendar shows the proposed schedule and Next actions shows whether it passed validation. Automatic uses the existing area controls and arming workflow. Changing the decision source or selected provider keeps approval for the current equipment and retires the old plan. New actions wait for a valid schedule from the selected source.

## What the provider receives

Energy Planner sends the selected provider the relevant tariff, solar, load, and weather forecast intervals, and the readings and targets needed by enabled devices. Climate planning uses derived comfort state and generic zone information. Vehicle and device labels are generic. Entity names, names of people, locations, credentials, and raw history stay local. Scheduled requests use Home Assistant's AI Task helper directly so raw prompts stay off the service-call event bus. A remotely hosted provider may process the request outside Home Assistant and apply its own logging policy.

Set **AI update interval (minutes)** under **Settings → Decision source → AI**. The default is 15 minutes and the allowed range is 1–240 whole minutes. Existing refresh intervals carry over. The old minimum request interval no longer applies. Planner requests the first schedule when eligible, then measures each interval from the start of the previous request. Only one request runs at a time. Planner skips scheduled requests blocked by provider unavailability, missing inputs or gateway reconciliation. Restoring eligibility or shortening the interval skips elapsed slots and waits for the next scheduled time. Sensor changes, device feedback and **Replan** run local checks without advancing the AI timer. **Explain** remains separate.

When export is the sole eligible provider target, unrelated sensor updates can trigger a fresh local check of a confirmed hold. This requires zero export throughout negative windows or an uncapped gateway throughout nonnegative windows. Only local tariff preparation may be running, with separate checks on its original deadline and settings. A changed tariff window or setting requires a new schedule.

Planner offers heating and cooling to the AI provider separately when the corresponding climate model is ready and has no blockers. Climate learning can continue while the provider schedules other eligible devices. Every proposed climate window still requires a valid temperature trajectory.

With estimated HVAC power and automatic climate policy, Planner can add local
tariff preconditioning to a valid AI schedule that leaves climate alone.
Powercalc alone cannot qualify a measured model. Without a ready climate model,
another control such as Export Limit must be eligible for the provider to return
a schedule. With only estimated climate enabled, AI mode waits for eligible inputs.
Planner checks the
combined demand and keeps the accepted schedule alone if preparation would
violate a constraint. Check the preconditioning diagnostic for `local_tariff`.

Invalid or expired schedules lose authority immediately. Planner waits for the next scheduled request, even if a device becomes available sooner. A long interval can therefore leave automatic control in Recovery longer. When meter freshness limits the plan, Planner schedules a local check half a meter lifetime before expiry, up to one minute in advance. Identical wattage reports leave the published revision alone until this window. A later meter report can also prompt a local check near expiry, including with a one-minute freshness limit. With healthy inputs and unchanged eligibility, a fresh household meter sample received before expiry can renew the local meter check even when the power reading stays the same. Planner validates the schedule again and saves the result before using it. An expired plan cannot be revived this way. Provider failures can delay retries further. Existing release deadlines, device checks and command limits still apply.

When Export Limit control is enabled, Planner waits for an in-progress gateway reconciliation before starting a new AI request. That lets the request use the settled set of eligible controls.
The request includes the minimum Export Limit hold time, the gap required between actions and tariff intervals with enough time left. Planner spaces adjacent windows when both holds fit. Each proposed export action has to fit within a single interval and use its setting.
A temporary zero-export action ends at its approved boundary even when the next price is negative. Restoring an unrestricted baseline and waiting for the gateway cooldown can allow export during the next interval. A confirmed zero setting that Planner does not own needs no restoration.

If all available intervals match the confirmed gateway setting and Planner has no release scheduled, the model receives an empty export interval list so it can leave the gateway alone.

The request asks the model to follow the configured priorities. For cost it compares import charges less export credits across the whole horizon, including negative prices, battery losses and the value of solar that could have been exported. It asks the model to check feasibility against the lower solar and upper consumption forecasts. Local validation still decides whether the schedule can run.

### Measurements and decision history

- Under **Energy**, optionally map **Net grid power sensor** (positive import, negative export) and **Net battery power sensor** (positive discharge, negative charging). Use signed power, such as W or kW. Leave a mapping empty if its sensor reports only one direction or uses the opposite sign. The planner samples these readings for scheduled AI requests. Neither sensor is required for automatic control or triggers replanning on its own.
- The snapshot includes whole-home load, measured solar and the two optional net flows. Missing, restored, invalid, future or older-than-five-minute readings are unknown. The source sample timestamp takes precedence over a later Home Assistant report. The model receives no inferred flow to fill a gap.
- Forecast quality includes overall, solar and load confidence where available, the mean absolute load error in kW from validation and the mean absolute percentage error on held-out solar observations. The latter uses each lead time’s calibrated error only when calibration is enabled. These are historical estimates, not guarantees.
- When climate control is eligible, the model receives the current mode and power, whether the load forecast excludes HVAC, and anonymous zone temperatures, targets, learned heating or cooling rates, passive drift and estimated run times. Mean active power is included only for a qualified mode without blockers.
- The next request can include unexpired windows from the last locally accepted schedule for the same provider, a known rejection code and up to five non-pending AI execution results from the last 24 hours among the latest 32 audit records. Results contain only action kind, time and outcome. A proposed window does not establish that equipment ran. Schedule memory and rejection feedback clear on disable, provider change or restart. The local execution audit survives a restart.

### Climate preconditioning

The model is asked to use the building as thermal storage. Before a price rise it should aim for the lowest supported comfortable cooling target or highest heating target when the change saves money and reduces demand during the peak. It should work back from the peak using the slowest room’s estimated runtime and allow for outdoor conditions, solar, export credits and past shortfalls. Room limits and configured equipment compensation still apply locally.

For the first qualifying price rise after at least one cheaper equipment cycle, the planner compares normal control with two example setpoints. The deeper one is the supported comfort limit. The shallower one is the closest distinct supported step to halfway between the forecast normal temperature at peak start and that limit. Examples require a free controller, time for the minimum cycle plus the AI timeout, and recovery coverage. Each room includes its effective low and high limits. Examples account for settled export limits and are withheld while EV charging or existing AI commitments could change site costs. The comparison includes projected room temperatures at both ends of the price period, peak HVAC energy, estimated net savings across the forecast, battery impact, comfort and recovery checks. It uses the current site forecast before other new AI actions. Each example uses its own target and start time. Estimated runtime accounts for passive drift before the price rise. Disabled learning or missing rates use the configured fallback lead. Zero base lead disables preparation and the configured maximum caps each window. The model receives the configured minimum saving and whether each example clears it. If zone compensation produces the same head target and zone power for both requests, only one estimate is supplied. The planner flags differences in individual thermostat targets it cannot price. If the predicted airflow changes, room rates and durations are marked unknown. If one option is blocked, already complete or cannot be priced, the planner keeps the other estimate and explains the gap. Local validation checks the requested comfort target and simulates the resolved equipment setting. Future zone decisions use estimated room temperatures at the proposed start. Closed zones use passive room predictions. The planner respects release holds and rejects economic schedules that rely on unqualified power estimates for a subset of rooms. If the thermostat allows only one target, the planner compares that target with normal operation. An unqualified model or missing evidence can leave the comparison unavailable.

The passive comfort estimate uses each room’s learned drift from its predicted starting temperature, capped at the length of the peak. The temperature forecasts assume normal control resumes at release. The planner does not force the equipment off during this period. The full joint proposal still has to pass independent validation before it can run.

The provider can also see the most recent observed preparation within seven days. Continuous five-minute readings during confirmed preparation and a reading at coast or release supply the observed duration, temperature change and target attainment for each anonymous room. This measures the observed part of the run. It cannot prove how much energy the action saved. Duration uses the actual sampling times. Each reading needs a source report in its own observation interval and after any recorded phase transition. Cached readings and older observations without timestamps or a preparation target do not qualify.

The selected AI Task entity must support structured data generation. Each request is limited to 192 KiB of encoded instructions and the configured AI timeout, which defaults to 20 seconds and covers both request preparation and generation. A response can contain up to 32 actions and one supported rationale, or explicitly report no action. Actions use timezone-aware start and end times within the available forecast horizon. Windows for the same device cannot overlap. The provider can request regular or Green EV charging, heating or cooling with a target in Celsius, the configured battery arbitrage profile, and zero or unrestricted export. Local limits can further restrict each setting.

## When a schedule can operate equipment

The model selects supported EV, climate, Enphase Profile, and Export Limit actions and their windows. Energy Planner independently prices the proposal, projects combined demand, checks its constraints, and rechecks live evidence before dispatch. Supported Enphase Export Limit settings and tariff rules still apply. A proposal with an invalid action or conflict is rejected as a whole.

For a compatible Enphase charger, Automatic allows the provider to choose
`charge_ev`, `green_charge_ev` or no action. A vehicle set to Green charge
allows only the solar operation or no action. Charge now and Off remain under
local control. The provider chooses a time window. Home Assistant computes the
amp limit and validates the full hold against load, solar, battery priority
and charger limits. An explicit Green preference can use local scheduling
when a provider times out, fails or is unavailable and no valid schedule
remains. A rejected reply or a deliberate no-action response does not trigger
this fallback. See [EV charging decisions](ev-scheduling.md).

Each window needs enough time for its equipment hold and release. Export Limit also reserves time for gateway confirmation and the configured cooldown. Removing an export cap requires sufficient forecast evidence to verify the unrestricted flow. Whole-site cost is unavailable when an active battery profile's behavior cannot be modeled.

A valid published schedule can issue a due action during a pending refresh or temporary provider outage until its original expiry. A change in provider or relevant inputs, a rejected proposal or expiry suspends new discretionary actions. Even **Force Active** requires a valid AI schedule for provider-directed actions. The local EV rules above still apply. A fresh validated AI schedule resumes Automatic when the existing approval and live checks still permit it. After restart, new discretionary actions require a fresh plan and the normal startup gates.

A routine state event schedules a fresh check of the decision inputs. The existing schedule can carry forward when the decision evidence is unchanged. Handling a provider reply uses the normal weather cache freshness rules, including when the reply is rejected.

When an export cooldown ends and all other evidence still matches, Planner can keep the accepted non-export actions while requesting a joint replacement. It checks them again against current conditions. New export windows must allow for the release of any existing export control and the required gap after release.

A change in household load, tariff prices, solar estimates, Daikin power, solar radiation, humidity, thermostat or room temperature, outdoor temperature, routine weather conditions, or battery or EV charge levels can trigger a new local check of a previously accepted schedule. Planner withdraws the old revision first. Both input snapshots must be healthy, the eligible devices and export policy windows must match, and the actions must pass the current price and equipment checks. A successful check cannot extend the original AI schedule, tariff, forecast or fallback deadlines. Pending provider replies still require matching request evidence.

Thermostat and room targets, EV charge targets, weather and irradiance forecast changes and severe weather conditions still require stricter checks. Even small changes across the battery reserve or EV target trigger a fresh check. For a selected vehicle, a charge update invalidates pending charger commands. A different vehicle, connection session, target or deadline prevents schedule reuse.

If another reading arrives before the check finishes, Planner can recheck the same schedule against the latest inputs. A timeout or temporary error from a provider request lets that check finish. If Home Assistant marks the provider entity unavailable, only an already published schedule with unchanged inputs can continue under provider control. Local EV choices follow the rules above. The schedule can only control devices once the new revision passes validation and is saved. An invalid reply still revokes authority.

When two consecutive half-hour feed-in prices are nonnegative, the planner can offer one window to remove an export limit. It checks the forecast for both periods and verifies both tariff blocks again before writing. A changed sign, missing block, forecast gap or unsafe export forecast on a subsequent planning check ends that combined authority. The original release deadline still applies if the provider goes offline.

A refreshed plan can retain charging without sending a second start. The controller checks the charger, vehicle session, target, active reservation and current projected load against the saved window. A measured increase in EV power counts once in the live grid check when the EV and household meters share timestamps at both samples. With incomplete measurements the check keeps its conservative margin.

Small changes to the measured EV reservation use the material-change threshold for schedule identity. Planner projects with the exact load on each refresh and checks actual headroom before dispatch. Changes to the import limit always require fresh decision authority.

Stops, releases, and restoration for equipment under Planner control have a local deadline committed before dispatch. They remain available when the model is unavailable. A new schedule can extend a verified window with the same device settings. A no-action result cancels queued actions and leaves committed closeout work in place. Manual overrides and equipment protections retain priority.

The Recovery sensor keeps the latest runtime AI schedule interruption in `last_ai_wait` until the next wait, a change away from AI or integration reload. Disarming control or pausing all monitored areas during a wait cancels the unfinished record. Compare `started_at` with `previous_valid_until` to see whether the last observed schedule was due to expire. The initial plan status, change category and refresh flag describe what Planner observed when the wait began. Missing evidence appears as null. `ended_at` records when Planner observed a valid schedule again. Other dependencies may still block control. The separate `recovered_at` timestamp describes startup recovery.

Diagnostics retain up to 100 changes to AI plans under `ai_decisions`. Each entry includes the time and first plan ID for a distinct summary, schedule status, rationale code, health, mode and proposed action windows. The change field indicates when inputs or eligibility changed relative to a published schedule. Repeated identical summaries share one entry. The separate `ai_execution` list shows AI outcomes within the last 100 audit records, including dispatch and rejection reasons. Repeated identical skips show the count and latest attempt time. Use device history to verify physical operation. This history starts after installation and contains no raw model responses or prompts.

Next actions and diagnostics show the decision source, schedule status, a bounded rationale, and projected EV readiness and climate comfort where evidence is available. The calendar distinguishes planned windows from confirmed activity.

See the [offline comparison with deterministic planning](ai-decision-comparison.md) for the projected cost, comfort, EV readiness and action counts across four fixture scenarios.

## Troubleshooting Review and Recovery

- Check the **Next actions** sensor’s `ai_schedule_status` attribute if no schedule
  was requested. `ai_disabled` means planning is off or the scheduler has stopped.
  `ai_no_eligible_inputs` means no enabled control area can currently
  be offered to the provider. `ai_input_fingerprint_unavailable` means Planner could
  not establish a stable identity for the current inputs. `ai_forecast_horizon_expired`
  means the forecast window has elapsed. Planner continues to recheck its inputs
  during Recovery.
- If a raw tariff attribute exceeds the refresh fingerprint limits, Planner
  uses validated tariff evidence to identify AI inputs and still checks live
  tariff data before accepting or executing a schedule. It suspends AI
  authority when it cannot verify the values of a custom provider object. Check
  `ai_tariff_fingerprint_issues` in **Next actions** or integration diagnostics
  for the affected entity, schema field, native type, and reason. The attribute
  omits tariff values and time-map keys.
- If Next actions shows an unavailable provider or an invalid response, verify that the selected AI planning provider is available in Home Assistant and supports structured AI Task generation. Restore or replace the provider and check the next scheduled result in Review. An accepted no-action result means the provider supplied a valid empty schedule.
- After changing the source or provider, check the selected decision source and schedule authority in Next actions. Wait for a newly accepted schedule from the selected source before judging the calendar or expecting Automatic to issue a new action. If authority expires repeatedly, inspect the input health and forecast coverage for stale or missing readings.
- If Automatic stays in Review or Recovery after a valid schedule arrives, check the **Mode** and **Recovery** sensors for the current blocking input, ownership recovery, or production approval. Follow the regular arming workflow if approval is required. If Recovery reports an unconfirmed closeout, check the device's actual state and the configured feedback entity before handing it back to Automatic.

The AI request includes anonymous thermostat availability flags in
`zone_limits` for offered climate operations or estimated climate planning.
Flags follow the configured thermostats even without room sensor mappings.
Closed, missing and assumed readings are ineligible. The model cannot
command individual zones or assume a closed zone can run.
Only the local controller can authorize a takeover and restore saved targets.

AI and deterministic schedules use the same Daikin command sequence. For
preconditioning on an already running AirBase, the local controller can
open an explicitly paired room when room demand and installer airflow rules
permit it. It first saves the controller's verified target for that mode.
If the target cannot be verified, the takeover stops before any write.

When adding a room to an existing safe airflow path, the controller waits
for the main target to register, opens the requested room, then waits for
both switch and thermostat feedback. When transferring airflow, it confirms
the new path before closing the old one and changing the main target.
Room targets must fit the updated thermostat limits. These waits use device
feedback with timeouts. A scheduled action alone does not confirm success.
The controller also checks rooms that should stay closed. It declines a
head change that could force one of their saved targets outside the new
range, since restoring it could require opening an unrequested room.
If a closed room needs cooling later in the same cycle, the controller
checks its saved target again after the pause and temperature thresholds
are met. A changed target or a manual override prevents the opening.

If Home Assistant confirms the new head temperature while the native
controller still reports the previous one, Planner can read the controller
again after 0.25, 0.5 and 1 second, within the 30-second read timeout.
It sends no duplicate temperature command. An unexpected target or a
persistent mismatch blocks the room opening.

### Reading local climate decisions

An accepted AI schedule can contain no provider actions while local tariff
rules add preconditioning. Look for `local_tariff` in the decision rationale
and the execution record's `planning_source`. For joint schedules the rationale code also includes the provider priority. Planner rejects provider replies
that combine actions with `no_opportunity`. Powercalc fixed loads remain
estimates. A physical meter and validated thermal history are needed for
measured-power climate optimisation.

When the import sensor supplies interval timestamps, local preparation waits
for an interval covering the current time. The start permission expires at
the interval end. AI climate starts recheck the live bounds before each takeover write. A boundary during takeover blocks further writes and allows rollback. During an existing local run, a late update can be covered for at most one planning interval. The next forecast period must begin at the expired boundary, cover the current time and agree with the current priced slot. Otherwise Planner hands back control with `import_interval_pending`. The original end and all safety checks still apply. A `local_tariff_reserved` rationale identifies a reserved window during refresh, without implying physical operation.

In AI mode, when estimated-power preparation targets a temperature outside a room's
comfort band, that room must have more headroom than the smaller of
1°C and the band width before it starts. For example, a room with a 21–22°C
band must rise above 22°C to join a 19°C cooling request. An active room pauses within 0.3°C of its limit. A verified
independent zone can remain off only if the remaining airflow is approved.
Without independent control, the whole system waits or hands back control.
A change to an owned zone combination requires a fresh decision. The adapter can refuse a head target that would alter a closed room’s saved temperature.

A deadline for another device does not end climate control using an old
snapshot. The next fresh planning pass checks continuing windows. If a
provider cites vehicle readiness or comfort without proposing any action
for that device, Planner describes the remaining proposals and reservations.
Elapsed windows no longer supply a priority.

For a sensor with live interval bounds, the normalized import price must
match the current projected slot within 0.00005 currency units per kWh
to allow four-decimal rounding. Planner forces a fresh check at expiry and
at the earlier of the next price period's end and the one-interval cutoff.

### Control status updates

Planner sensors, binary sensors, switches and the vehicle selector skip duplicate coordinator reports. Recovery timestamps and elapsed times describe the last published snapshot. Use `waiting_since` or `sampled_at` to calculate elapsed time from that snapshot. Current state, Next actions, Decision summary and Plan health retain the last published plan ID and timestamps when only refresh metadata changes. Forecast age, weather cache timers and fallback countdowns also describe the last published snapshot. A change to readiness, control evidence, a blocking reason or availability still updates the entity immediately.
