# EV charging decisions

The EV planner evaluates physical charging schedules against the vehicle's mapped
SOC target and next local ready-by time. It extends requested input coverage through
ready-by, up to 48 hours. Missing forecast values remain missing; they are never
filled with an invented future tariff or solar prediction.

From Home Assistant 2027.1, the planner entry must be enabled and migrated
before you can edit EV settings or vehicle profiles. If Home Assistant blocks
configuration after an upgrade, resolve any setup or migration issue first.

## Charging mode on the vehicle device

For an Enphase EV charger, open **Configure → Planner settings → EV**. Check the
suggested charger switch, plug, charging feedback, power and **Charging Amps**
number. Suggestions use the Enphase device and config entry, so renamed entities
work. If multiple chargers are available, choose the switch first. Confirm the
current limits, voltage and one or three charging phases. Green charge and Charge now require
matching controls, a current limit in amperes and the Enphase mode select and
mode sensor. The default charge level number controls a different setting.

Open an individual **Vehicle** device and set **Charging mode**. Each preference
survives restarts, unplugging and vehicle swaps until you change it, including
**Charge now**. A shared charger acts only on the identified vehicle. Changing
another vehicle's preference leaves the current session alone.

| Mode | Behaviour |
| --- | --- |
| Automatic | Uses the existing strategy or the accepted AI schedule. This is the default. |
| Green charge | Charges towards the target using forecast surplus solar. A shortfall at departure is acceptable. |
| Charge now | Requests the maximum configured rate up to the target, bypassing economic scheduling. Selecting it while connected is an explicit request even in Review. The separate timed Charge now service remains available. |
| Off | Stops charging and prevents scheduled starts, including preconditioning. |

Automatic operation still requires armed EV control. Device availability,
connection, manual stops, target and site capacity checks still apply. Vehicle
sensors show charging status, current limit, forecast surplus, next adjustment,
estimated completion, expected departure SOC and a diagnostic decision reason.
A missing estimate means the available schedule cannot establish it.

In Review, selecting **Charge now** starts one explicit session. Selecting it
again retries a blocked request. Changing the mode ends an active request.
The safety timer allows at least an hour and extends to the estimated time
to target at the charger's minimum supported current. Target feedback and
earlier safety deadlines still stop the session. Future plug-ins require
armed control or a new explicit request.

### Green charge

The planner takes the lowest available power across the complete next hold,
including partial forecast intervals. It subtracts household demand, planned
climate loads and other EV reservations, checks current measurements and rounds
down to a supported whole amp. For example, 3.5 kW at 230 V on one phase allows
15 A. If the minimum cannot be sustained, the planner waits for a complete
window. Green charge ignores the economic earliest start time and can
finish a hold after the ready-by time. Missing forecasts prevent starts and increases. Cheap or negative
prices never add a grid top-up. The hard price ceiling remains in force.

If charging is already underway above the configured charging rate, Green
charge can reduce the current to fit both the rate and available solar.
For example, at 240 V on one phase, a 7 kW limit allows up to 29 A.
Planner pauses charging if solar cannot support the minimum, a hold prevents
the reduction or the daily adjustment allowance is exhausted. A valid
charger setting above the planning limit alone does not trigger a setup alert.

**Green charge solar priority** applies across vehicles on this entry.
**Battery first** reserves the home battery's charging capacity by default.
It reserves at least the measured battery draw during the initial window,
even at a reported 100% charge.
When synchronized readings show battery charging and export, Planner uses the
measured charge rate for the initial window and caps the extra allocation at
measured export. At zero grid flow, the car can keep using its existing
share. Planner carries remaining battery capacity into later intervals.
**EV first** gives the vehicle first use. **Shared** divides available power
equally and lets the EV use spare battery capacity. Without a configured
battery all surplus is available. An unavailable mapped battery blocks Green charge.

When the home battery is full and the site is exporting, Green can use
expected solar and household demand for the first hold. This requires fresh
solar, household, grid and battery readings from the same sample. Planner
uses the smaller of solar left after home and battery demand and grid
export after excluding battery discharge.
It still checks the entire window for falling solar, rising demand, other
reservations and the price ceiling. Later intervals use the conservative
forecast bounds. A change in conditions can cause temporary grid imports.

With confirmed zero export, solar production can fall to match household
demand. Green charge sizes the current from forecast solar across the full
window, ignoring measured solar production. It still reserves household,
climate and battery demand and checks grid limits. Pending or unconfirmed
limits do not qualify. A pause on gateway writes leaves verified readings
usable for Green charging. This also works with a mapped gateway when Planner
export control is off. Forecast errors can cause temporary imports or
battery discharge during the hold.

For a Green start with an Enphase update status sensor, Planner sends one
start and allows up to 90 seconds for pending feedback under the normal
timeout settings. The allocation deadline still applies. Changes to the
vehicle session, charger limits or manual mode can interrupt the start.

In **Advanced settings**, set the hold to 30–120 minutes (default 30) and the
rolling 24-hour adjustment allowance (default 24). The hold starts when the
charger confirms the amps, even if charging feedback arrives later. It survives
restarts and brief gaps in charging feedback. A passing cloud may cause temporary imports.
Grid import or battery discharge above 100 W on readings at least a minute
apart can reduce current or stop charging once the hold has expired. When the grid
and battery report together, a shortfall can switch between them. A gap longer
than the planning interval plus one minute restarts this check.
After a stop, continuing readings of the same shortfall prevent an immediate
forecast-based restart. If an AI-selected Green window is still active after
the hold, a sustained shortfall ends that fixed-current window. The provider
can select a new window once the shortfall clears.
After the hold, increases require at least 2 A. A necessary reduction can be
smaller. Charging pauses if a reduction is needed and the allowance is used up.
Changing the current externally protects that setting for an hour. Safety stops
and explicit mode changes take precedence.

For Green charge and Charge now, the planner saves the native Enphase mode
and verifies Manual before changing the current. Switching to Manual can start
charging at the old setting. The planner first checks that the site can support
the higher of the old and requested currents.
Enphase briefly suspends charging when the current changes. Planner allows up
to 60 seconds for the charger to resume and report fresh power. A running
current change needs that extra minute before the full hold can begin.
Green starts must also fit the configured minimum EV dwell time. Local plans,
including fallback during an AI outage, allow another minute for Manual mode
handover. Reaching the SOC target can end a session sooner.

If the planner sends the Manual command but cannot confirm it, it attempts
one immediate stop while the same vehicle session is still under its control.
If the stop cannot be confirmed, the planner keeps the capacity reservation
and recovery deadline. On release it restores the previous native mode only
while it still owns Manual for that
vehicle. A shared charger discards the old session without issuing commands
when the vehicle changes. An unconfirmed current write counts against the
adjustment allowance. If the native mode changes externally or a mode write
times out, check the charger and explicitly change the vehicle preference
to resume management. The same applies if the native mode cannot be verified
at unplug or a vehicle swap. Within one session, missing feedback blocks
restoration until the charger can be verified again. When the receipt sensor is configured, an empty
update history is acceptable before takeover. Any existing mode receipt must
agree with the charger. After a mode write, the planner requires a matching
confirmed receipt before it proceeds.

## Scheduling and readiness

Charging remains continuous when the existing continuous setting is enabled.
The charging-strategy selector can explicitly select Continuous, Split, or Adaptive;
existing entries resolve their previous boolean to the corresponding strategy. Adaptive allows
pauses when they are economical and the readiness deadline remains attainable.

The default readiness buffer is 30 minutes. It is a soft objective: the planner
first tries to meet the actual deadline, then the buffer, then compares costs and
preferences. It reports expected/conservative completion, remaining margin, and
the latest start among schedules it actually validated. That last value is not a
proof that no later feasible start exists.

The deterministic search is bounded to 2,000 candidate evaluations and runs off
the Home Assistant event loop. It retains a separately generated earliest-feasible
candidate. It does not claim a globally cheapest solution. Diagnostics distinguish
valid schedules, provable capacity/price shortfall, incomplete forecast coverage,
and search that did not find a feasible schedule.

### Starting an idle charger

While the charger confirms a requested current limit, consecutive fresh 0 W
readings preserve the planned reservation if both the switch and charging
feedback remain off. This lets Automatic and Green charging start at the
confirmed limit. Actual draw, stale or unavailable readings, and unplugging
still trigger safety checks.

When an automatic start is eligible, the optimiser deliberately evaluates a
schedule that skips the current interval. Split and Adaptive test whole charging
windows before reserving refinement for each start choice. All strategies test
contiguous lower-power runs when forecasts or the command allowance favour a
fixed setpoint. An off charger control calls for a new
comparison even if separate charging feedback is unavailable or still shows the
previous session finishing. Fresh measured draw takes precedence. The planner
rechecks the switch before dispatching a planned continuation. It compares both
schedules using conservative delivery and the same charging limits. If the later schedule is
at least as good for readiness and dwell, the planner can defer a new start whose
saving is zero, negative, or depends on uncertain energy sourcing. The configured
carbon preference can justify a start with a higher estimated cost. If neither
schedule can meet the buffer, the comparison favours preserving the remaining
time before ready-by. Future starts respect an active minimum pause. An immediate
start may break that pause if waiting would leave the vehicle below target.
Export reconciliation defers cost- or policy-driven starts until the planner has
a current export projection. Readiness-driven starts and safety stops remain eligible.
Manual charging and the opportunistic low-price policy keep their precedence.

Decision summary and the EV calendar show the two candidate start times,
conservative finishes and estimated costs when available. The Decision summary
also exposes the latest automatic idle-start comparison from the bounded execution
audit, including the dispatch time, outcome, and the reason it started. An
interrupted confirmation or follow-up retains the dispatch timestamp and comparison.

Available EV power is calculated from the grid-import limit, conservative solar
and household-load forecasts, and committed HVAC demand. A start/stop charger must
fit at its full configured rate. Battery discharge is never assumed to create safe
headroom. Existing cross-entry reservations remain the final execution safeguard;
this feature does not jointly schedule multiple EVs.

### Daylight preference and peak prices

Daylight is an economic tie-breaker, not an instruction to maximise charging
before sunset regardless of price. A complete daylight candidate is compared
with the ordinary ready-by candidate using delivered energy and effective cost,
including partial intervals and solar export opportunity cost. Seed estimates
are reported at four-decimal currency precision.
These seed estimates do not discard daylight options: cheaper overnight seeds
may lack physical capacity or miss the readiness buffer. Continuous schedules
still need one contiguous window; split candidates can combine daylight and
ready-by capacity without duplicates.

The physical optimiser revalidates every candidate against capacity, the actual
ready-by deadline, the configured readiness buffer, price limits, action limits
and minimum dwell. Only after these checks does it rank estimated cost before
daylight energy. A costlier daylight slot remains eligible if required for
readiness, but a 40 c/kWh evening slot does not displace a 9 c/kWh morning slot
merely because it is still daylight. Explicit active Continuous or opportunistic
charge-now intent keeps its existing precedence. Carbon preferences and economic
schedule-retention thresholds remain configured objectives; daylight does not
bypass them. A retained cheaper night schedule is valid with daylight enabled.

Decision evidence reports both seed candidate costs, whether daylight was
selected, and whether physical and economic validation displaced it. Candidate
comparisons are modelled estimates; they are not measured savings or proof of
successful charging. A combined daylight/ready-by explanation does not claim
cost neutrality: learned charging rates or physical validation can raise the
final estimate above a seed estimate. Enabling daylight does not require actual
solar surplus; surplus already lowers effective cost when
forecast evidence supports it.

## Charging observations

If your vehicle sends telemetry to A Better Routeplanner (ABRP), you can map its
percentage **SoC** entity to **Vehicle SOC sensor** in the tracked vehicle profile.
Verify the percentage updates during home charging before relying on it for
automatic planning. ABRP can continue to show its last value while the vehicle is
parked. Use charger-side connection and fresh charging feedback for control and
delivery verification. Map the target-SOC input separately and use ABRP only
for the vehicle's SoC, since its charging state comes from the same telemetry.
[A Better Routeplanner telemetry and update behavior](https://www.home-assistant.io/integrations/abrp/#data-updates)

Optional measured charging power accepts W or kW. Optional cumulative energy
accepts Wh or kWh. Observations older than ten minutes are not used for learning.
Measured energy takes precedence over integrated power. The existing configured
charging-power calibration remains available when measured history is insufficient.

When a sensor provides `sampled_at_utc`, its actual sample time is authoritative:
cached reports cannot refresh it, and malformed, missing or naive values in
that explicit field fail closed. Sensors without that field retain the normal
Home Assistant report-time fallback. Confirming a power reduction also requires
the sample to follow the command. Fresh measured power above the configured rate
raises the retained grid reservation; low or unavailable telemetry alone cannot
shrink that reservation.

Observed capacity survives a concurrent start rejected before dispatch. Unissued
requested increases do not become physical evidence, and a confirmed reduction
retires the previous peak. A failed capacity save still requests a safety refresh
to retry durability checks before new commands.
Command confirmations are reconciled before asynchronous bookkeeping so later
power readings remain authoritative, including if telemetry then becomes unavailable.
Listeners consume each power event's sample rather than a later state-machine
value. The confirmation sample timestamp retires older queued readings, so they
cannot reinstate a peak after a proven reduction.

Compact statistics are retained for aggregate performance and SOC bands below 60%,
60–80%, 80–90%, and 90–100%. A band requires three sessions and 60 observed minutes.
The conservative efficiency estimate includes a 10% margin. Sensor or capability
changes invalidate incompatible learning without clearing unresolved session spend.
Raw location and trip history are not recorded.

## Battery and cost estimates

When battery inputs and an observed supported self-consumption or backup profile
are available, the planner compares baseline and EV schedules using chronological
battery energy, reserve, rate limits, and conversion losses. Solar used in the EV
can therefore have a cost beyond the lost export payment: it may replace energy
that would have avoided a later household import.

Terminal usable energy is valued using the median nonnegative import price in the
last three known forecast hours, adjusted for discharge efficiency. No value is
invented for forecasts outside the available horizon. Missing or opaque battery
behaviour is identified in diagnostics; opaque profiles use conservative self-consumption
and backup scenarios where those models are supported. When Enphase profile
control is enabled, idle starts also account for a change from the observed
supported profile during the planned charging session. Idle comparisons check
these battery scenarios against both point and conservative forecasts. With a known battery and
incomplete modelling inputs, the idle-start comparison also checks sensitivity
to paying the import tariff for the EV's energy. Physical grid limits govern
charging headroom.

The idle-start comparison prices displaced exports using conservative and point
forecasts. If a cap applies, both use the same cap as the whole-home cost estimate.
It reports the higher estimated cost and checks the saving within each forecast
before authorizing a cost-driven start. Conservative forecasts govern import headroom. Curtailed
solar has zero export opportunity cost. Solar that could charge the home battery
still has the storage value modelled above. The battery simulation prices
charging and idle periods separately when an EV completes partway through an
interval. All reported savings are modelled estimates.

A confirmed export cap still applies to the current interval when the export
control service is unavailable. Later intervals use validated limits or eligible
tariff intent. Unverified export feedback earns no credit for avoiding a negative
feed-in tariff.

A retained feasible schedule is changed economically only when savings meet both
the default absolute threshold of 0.50 tariff-currency units and the 5% relative
threshold. Before an idle charger starts, deferral can supersede a retained
immediate start if a later schedule preserves readiness and dwell and the comparison
finds no clear saving from starting. Adaptive mode also uses a default 15-minute dwell.
Safety, price limits, and readiness take precedence over economic stability.

## Price policy and session budget

Existing installations retain hard price ceilings. New installations default to
Departure priority, but above-normal-price charging requires an explicitly entered
emergency ceiling and positive extra-spending budget. Configurations with no price
ceiling retain their existing eligibility.

Departure priority first checks whether normal-price intervals can reach the
target. An active Continuous session pauses when the current price is above
the normal ceiling and a later normal-price run suffices. Automatic starts
and increases expire at the earlier of the current tariff boundary and the
end of the current allocation. The planner reassesses charging at that boundary.
An independent stop timer allows consecutive normal-price allocations to run
without interruption. It ends the run before a gap, a lower power limit or
an unfunded premium interval, including during a household-load outage.

The planning definition of extra spending is grid energy multiplied by the amount
that the import price exceeds the normal ceiling. Execution conservatively budgets
commanded energy at the emergency ceiling, without assuming solar credit. Fresh, aligned
energy-meter intervals at an unchanged observed tariff settle against measured
EV energy and that tariff; missing, reset, or ambiguous intervals retain the
commanded upper bound. Premium
commands have timed stop deadlines and include confirmation/stop latency in their
budget allowance. If an owned session moves into premium pricing without a
valid paid lease and renewal fails, including during a pause, the planner
requests a safety stop. An uncertain stop retains ownership, capacity, and spending
exposure. A confirmed disconnect resets the session budget; an unknown connection
state or restart does not.

Device/network failure can prevent a requested stop, so monetary limits describe
command authorisation and conservative accounting, not a guarantee that a faulty
charger will cease consuming energy.

## Optional variable power

Map a Home Assistant `number` entity with A, W, or kW units and a measured charger
power sensor. Enter allowed minimum and maximum setpoints. Current controls also
require conservative phase voltage and a phase count of one or three. The maximum
configured rate remains an upper bound. Commands intersect configured and entity
limits and round down to an advertised step. Below the minimum nonzero setpoint,
the planner stops charging.

Starts/increases reserve load and persist recovery metadata before setting the
limit and starting. Failed or uncertain limit confirmation cannot fall through to
an unrestricted start. Reductions release capacity only after the lower limit and
fresh measured load are confirmed. Original limits are restored only after a
confirmed stop. External limit changes are treated as manual conflicts.

The Decision summary sensor's `ev_optimization` attribute contains the selected
strategy, completion/margin evidence, capacity exclusions, cost assumptions,
spending information, search status, and retained-schedule comparison. These are
deterministic inputs to explanations; AI cannot authorise commands.

Measured energy settlement uses sensor report timestamps and retains commanded
spending for the interval after the latest report. A repeated counter value
retains commanded spending if either power reading shows draw or SOC rises.
Fresh aligned readings consistent with zero delivery can settle at zero.
Calibration compares delivery with the commanded
setpoint; changing the performance schema invalidates learned estimates while
preserving session spending. Delayed power feedback can confirm a pending
reduction on a subsequent update. A confirmed stop with a failed original-limit
restore retains recovery ownership until restoration succeeds.

Current-slot requirements apply to retained schedules as well as generated
candidates: an eligible active Continuous session or low-price charge-now request
cannot be displaced by a cheaper future window. Valid zero-delivery intervals
count toward learned session duration. Diagnostics report the configured or
Recorder fallback until measured statistics meet the model's observation threshold.

Expiry of a charging lease requires a confirmed stop, including when the saved
charger baseline was on. Confirmed stops end spending accrual even if restoring
the original number limit remains pending. Economic schedule retention compares
feasible cost choices; daylight cannot force replacement with a more expensive
schedule.

Confirmed stops also close the preceding telemetry sample's billing exposure,
so a later refresh cannot debit it again. A retained capacity reservation does
not accrue session spending while charging is observed off.

With shared-charger vehicle profiles, number commands use the same captured
vehicle-session guard as start/stop commands. Measured calibration identity
includes the resolved vehicle. A confirmed unplug resets session spending and
discards incomplete measured intervals; uncertain handoff preserves spending.

## Vehicle reconnection

When the charger reports an unplug, Auto stops trusting the previous car’s
connected port reading. The block survives restarts. A port disconnect followed
by reconnection allows normal detection again.

For a car that misses brief disconnects, edit its tracked vehicle profile and
set **Vehicle charging power sensor** to that car’s own measured charging
power in W or kW. Leave it blank if only shared charger power is available.
The sensor needs a timezone-aware source timestamp in `sampled_at_utc` or
`timestamp`. Home Assistant receipt time and changes in battery percentage
alone cannot establish identity.

Auto can recover while the charger reports active charging if exactly one
vehicle matches the home and port checks and that car reports positive power
sampled after reconnection within the last five minutes. The SOC and target
checks still apply. A new sample can confirm the car even if watts are unchanged.
Charger feedback must be at least as recent as the connection. Recovery never
resumes a command from the old session.

Restored values cannot prove a disconnect. After restart, Auto rechecks power
before reusing a power-based confirmation. A delayed report from this connection
can veto recovery even when too old to confirm identity. A charger availability
outage preserves the original connection time for conflict checks. Confirmation
requires fresh evidence after availability returns.

If another vehicle reports charging power in the same session, Auto withholds
recovery and revokes any identity established from power. The conflict survives
a restart and sample expiry. Confirm the vehicle manually or wait for a port
disconnect and reconnect. A charger unplug clears the previous power evidence.

If charging hasn't started or evidence is missing, confirm the connected car
using **EV vehicle**. Manual selection lasts until unplug or a selection change.
Choosing Auto again requires independent evidence.

## Bounded operation during household-consumption outages

Known outages use the quality-approved load forecast for the configured grace
(default six hours), with an additional 1 kW upper-load uncertainty allowance.
Existing charging can continue at no more than the current setpoint. Scheduled
starts can use the same conservative capacity during the grace period. New
starts wait while recovery is pending or when the grace period has expired.
An outage cannot authorise premium charging outside a scheduled allocation.
If an existing session stops before a continuation is sent, the planner
requires a fresh start decision.
Normal import-limit and shared-reservation checks still apply. Variable-power commands
use confirmed current-limit handling; if safe reduction cannot be established, pause.
Forecast-only authority expires at an execution deadline and is never renewed by replans.

`ha_energy_planner.charge_now` authorizes 1–240 minutes (default 60) of charging outside
normal economic windows/price ceilings. It does not bypass capacity, connected-vehicle,
SOC, recovery or charger checks. Its expiry and the earlier outage deadline are enforced
by the actuator timer. `ha_energy_planner.cancel_charge_now` stops and applies the normal
one-hour manual-stop hold. Vehicle swaps/unplug continue to invalidate session overrides.

The adapter also checks the charging lease before every start/retry and while
waiting for confirmation. A dispatched start that reaches its deadline requires
a safe stop; delayed successful feedback cannot renew authority. An unconfirmed
stop retains recovery ownership and capacity for the existing retry policy.

The first valid household consumption reading ends an outage. Its source timestamp
must be at or after the outage start, no later than now and within the configured
sample age (1–30 minutes, default 15). Use Home Assistant report times only when
the source provides no sample timestamp. Restored states cannot end an outage.
Invalid readings retain the existing outage budget and power ceiling.

Committed full sample recovery wakes startup recovery immediately. One fresh safety
validation, safe-state restoration, final preflight and activation verification are still
required. This never re-enables disabled device controls. Recovery stages and sample-age
limits are exposed alongside the existing remaining-budget and uncertainty attributes.

EV start and stop commands share one mapped charger switch (or `input_boolean`
helper). Separate command buttons are retired. Upgrades retain an existing
charger switch and remove old start/stop mappings; entries with only separate
controls require a stateful control before EV operation can resume. Saved
command identity remains recovery evidence, and a confirmed switch-off is
required to release charging owned through an old command endpoint.


## EV stop confirmation

When the mapped charging sensor reports active charging and the vehicle has no
confirmed disconnect, the planner sends a stop even if the charger switch still
reports Off. Charging feedback can arrive before the switch update. The planner
checks again before retrying and skips writes when the switch is Off and
feedback shows charging has stopped or the vehicle is unplugged. A stop
dispatched against active charging feedback requires both an Off switch and
stopped or unplugged feedback for confirmation. The switch has its own
confirmation window once stopped feedback arrives. Brief gaps in charging
feedback can settle within the confirmation window, including after a
compensating stop. `Finishing` is stopped feedback. A plug sensor state must
explicitly report a disconnect to serve as unplugged evidence. Unconfirmed
automatic stops retain the existing failure backoff.

## Vehicle suspension and waiting

`SUSPENDED_EV` and `SuspendedEV` mean the vehicle is declining or pausing offered
energy. `SUSPENDED_EVSE` / `SuspendedEVSE` mean the charger is withholding energy
and do not by themselves block a permitted start. These meanings follow the
[Open Charge Alliance status definitions](https://openchargealliance.org/wp-content/uploads/2025/05/Using-OCPP-with-CHAdeMO.pdf).
Neither vehicle suspension nor zero power proves the battery is full. For example,
79% SOC against an 80% target remains unmet; missing SOC remains uncertain.
The charging-status sensor shows the vehicle wait and exposes `soc_target_met`
separately. Future schedule completion and savings remain modelled estimates.

Automatic starts wait during vehicle refusal, including Adaptive, Continuous,
Split, saved legacy schedules, degraded-load fallback and execution of an older
plan. No charging or power-limit command is issued just to test a current refusal.
If refusal arrives during start confirmation, including after a service error,
the adapter stops retrying and makes one bounded safe-stop compensation. Permission
must be confirmed off; inactive vehicle feedback alone never proves that. A
confirmed compensation is expected waiting, not successful charging or a failed
charger. Unconfirmed compensation retains ownership, grid capacity, conservative
billing exposure and the existing safety-stop recovery/backoff rules. Refusal
observed during a failed power-limit write is also retained before compensation
changes feedback; the power-limit failure remains recorded as a failure.

The wait is persisted for the vehicle/session and mapped charger topology. A
planner stop may change feedback to `SUSPENDED_EVSE`; that does not erase the wait.
A verified disconnection/new plug session, changed vehicle/control mapping,
changed known target, or positive charging feedback allows reconsideration.
Current vehicle refusal takes precedence over a target change or contradictory
connection sample. Changing power tuning alone does not reset the wait. A new
SOC sample below target never resets it by itself. `Finishing` is a stopped
transaction state, so it does not count as positive charging evidence for a reset.
Verified unplug evidence survives repeated contradictory refusal reports; a new
session with current refusal remains blocked on its own evidence boundary.

An explicit **Charge now** / manual start may reset the remembered wait for one
attempt when current feedback permits charging. It cannot override live refusal
or unknown/faulted feedback during a remembered refusal. Charge now returns
`waiting_for_vehicle` for an expected refusal, creates no running override, and
leaves the SOC target unchanged. Rejected or unconfirmed manual starts retain the
remembered wait; a blocked attempt does not invent a fresh vehicle refusal or
replace its original evidence. Only confirmed active charging clears that wait. When a refusal timestamp is known,
the positive charging report must have a valid source/report timestamp at or after
that refusal; an older cached report or an invalid source timestamp cannot reset it.
Automatic replans do not repeat a refused manual attempt. Resolve the vehicle-side pause, change the target if appropriate, or
unplug/replug before trying again. Real issued commands remain counted in the
action allowance; no-command waiting does not consume it or create failed history.

**Keep charger On** retains its existing stateful permission behavior after the
measured SOC reaches target. It can enable preconditioning permission while the
vehicle declines traction-battery charging, without reporting active charging.
It cannot bypass tariff, capacity, safety, expiry or power-limit restoration rules.

These behaviors are verified with deterministic tests. Live acceptance still
requires observing the actual vehicle status, charger switch, meter and SOC across
a refusal, confirmed stop, restart and new plug session. A passing repository gate
does not establish physical charger behavior or measured energy savings.


Refusal-evidence storage errors cannot abort a safety stop. The wait is retained
in memory and its durable write is retried on a later cycle; persistence across
restart cannot be guaranteed while storage is unavailable. Verified tracked-vehicle
unplug reconciliation clears an older wait even when no disconnected telemetry
sample was collected. Its captured unplug timestamp protects refusal received in
a newer session while reconciliation was queued or awaiting storage.
