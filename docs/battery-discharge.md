# Legacy native full-power battery discharge

This protocol is separate from the [weekly schedule manager](battery-optimisation.md). Its expiry requirements apply only to the native command path.

## Required native command support

Energy Manager for Enphase supports weekly schedules. Its schedule
actions report no native expiry support. The legacy executor must withhold
starts until a provider implements and verifies the contract below.
Do not implement it with an HA timer, a schedule switch or a delayed delete.

The mapped gateway's loaded Enphase entry must expose
`runtime_data.coordinator.battery_discharge_runtime` with protocol
`enphase.native_discharge.v1`. This is a proposed interface, not an
existing Enphase API. Verification must include offline expiry, restart,
late delivery, manual takeover and interruption tests on supported firmware.

* `snapshot(command_id)` returns a fresh, synchronous, coherent verified
  readback for that command (None for admission). Report a stable site ID,
  the mapped profile and SOC entities, nonblank string inventory revision, UTC sample time, absolute
  reserve, full AC discharge rating, SOC, grid power (positive import),
  battery power (positive discharge), battery-to-grid, household and PV kW.
  The interlocks in battery_discharge.py require explicit positive evidence
  including a complete schedule inventory, no competing charge, installed
  site authority, grid and backup safety. A command cannot change any
  persistent profile, reserve, schedule or export limit.
* `async_start(request, guard)` must recheck the synchronous guard immediately
  before sending, compare the site and inventory revision atomically and
  reject conflicts, expired requests or duplicate IDs. The device must
  enforce the absolute UTC deadline and SOC floor independently of both
  HA and the cloud. It must continuously interlock grid charging, profile,
  gateway and schedule changes, outages, backup, installer and VPP rules.
  Full power only. Never infer rate control from gateway watts.
* `async_cancel(site, command_id)` irrevocably fences even an in-flight
  request, stopping only that exact owned command. It must be idempotent,
  preserve external changes and never edit user schedules. Neither return
  value is confirmation. Report a command-bound terminal state only after
  verifying no pending or future application is possible. A superseded
  command is terminal only after the same fence. Keep terminal evidence
  available across restart. Missing evidence must never mean idle.

## Planner permissions and lifecycle

Map the Battery SOC sensor in **Settings → Energy, grid and battery**.
Enter the exact inverter rating in kW (for example, 7.68).
Leave **Allow automatic battery discharge to grid** off for
advice only. Existing opt-ins carry over on upgrade and may permit weekly
schedule management. A start also requires
Enphase Battery Export Control, armed Automatic Control and independently
authorised Enphase Export Limit Control for verified site protection. The
latter can change gateway settings under its own policy. Discharge does
not turn on any other control or switch the profile. The system must
already be in Self-Consumption. An EV or climate grant cannot authorise
the battery.

The local comparison checks the immediate trade independently under both
forecast paths. The lower standalone benefit must cover the five-cent
threshold after adjustment for elapsed time and lower live export power.
At admission the calculation deducts missed revenue without scaling down
future replacement costs. An unsent local rejection rolls back the reserved
attempt and cooldown. Terminal readback after a trading boundary queues a
fresh plan for the new interval.
The supervisor can retire the existing fractional remainder when the
opportunity disappears. A revised trade must end at the original deadline.
The supervisor cannot extend the end or retry the start.
Starts share the Enphase action budget and respect the command cooldown.
The request includes a hard site export trip in kW. The provider must stop
rather than modulate discharge if that limit would be exceeded.

The Planner Store reserves the site, command ID, inventory revision,
power, floor, cap and UTC end before the write. Readback follows every
ten seconds, with a 20-second pending deadline and a 30-second maximum
to observe physical export. Both deadlines run from the durable request
timestamp. A first confirmation or observation after its deadline triggers
cancellation. After a successful cancellation call, the supervisor suppresses
duplicate writes for up to ten seconds while continuing to check readback.
A failed call, restart, changed provider or late confirmation permits an
immediate retry. Changes to interlocks, reserve or export safety thresholds
and physical export state also trigger a retry. Small power fluctuations
within the same operating state do not. Only verified terminal evidence releases the reservation.
Readback must be at least as recent as the request. A failed response is ambiguous. The supervisor
retains the reservation and fences the original token even after a
restart or loss of authority. An unresolved fence blocks ordinary unload
and conflicting discretionary commands. Entry deletion retains unresolved
recovery records. A malformed record without trustworthy ownership remains
unresolved and blocks discretionary gateway and battery commands. Independent
zero-export protection retains its normal gateway checks throughout recovery.
A superseded export forecast cannot authorize a new start. Offline termination is the
device's responsibility.

Look for `battery_dispatch` on Current state, Next actions, Plan health
and Decision summary. A request can progress from requested to pending,
confirmed and observed. Observed requires synchronized battery discharge,
directional battery-to-grid flow and site export. Cancelling remains
unresolved until completed, cancelled, superseded or failed readback.
Plan diagnostics include the last 20 transitions when a plan is available. Calendar windows
remain forecast recommendations. No simulated income enters measured
savings and a power sample alone never establishes realised revenue.

The start guard rejects a live SOC more than half a percentage point from
the value used to price the trade. The device trip is the lower of the
configured site ceiling and any verified gateway limit. A tighter limit
during admission invalidates the request. A new coordinator cannot adopt
the prior process's start authority, even if it receives an otherwise
healthy plan before listeners register.

For each forecast, live repricing deducts the larger of the directional
battery export shortfall and the total grid export shortfall once. This
accounts for disappearing solar surplus without counting lost energy
twice. Observation also requires at least 95% of the rated battery power,
positive directional export and net site export, with a positive remaining
margin on both paths. A reduced output is never used as a new rate target.
