# Enphase battery export recommendations

**Enphase Battery Export Control** defaults to off. Turning it on opts into
recommendations while Planner runs, including in Review. Even with Automatic
Control enabled, Planner cannot safely schedule discharge through the current
Enphase integration. The switch alone grants no profile, schedule or gateway writes.
See [full-power discharge](battery-discharge.md) for the separate, default-off
execution permission, required native safeguards and recovery behaviour.
Existing profile and Export Limit controls keep their independent permissions.
Turning the switch off hides recommendations from the calendar and sensors
immediately. The next plan refresh replaces the previous decision.

With the AI decision source selected, enabling recommendations includes
the generic operating profile, capacity, power limits, efficiency, minimum
profile hold and wear cost in the scheduling request, even when the provider
cannot select a profile. The allowed commands stay unchanged. Planner withholds
recommendations if the projection fails or a profile restoration conflicts.

## Update timing

In **Advanced → Planning and priorities → Update interval (minutes)**,
choose 1–60 minutes for regular integration updates. The default of 0 follows
your household planning interval. Changing this setting reschedules the
coordinator without changing slot lengths, the AI provider request interval,
source polling, device cooldowns or ownership. Sensor events and control
deadlines can still cause earlier updates. Ordinary updates can coalesce.

With Planner and battery recommendations enabled, the coordinator also
checks at five-minute UTC boundaries, even with a 15-minute household plan
or a longer update interval. It refreshes the shared inputs and projection.
Both decision sources use the same local battery comparison. Amber import
and feed-in changes keep their native timestamps. A spike from 19:05 to
19:10 is valued only for those five minutes. A longer forecast price applies
across its covered trades, with no extrapolation into gaps. If an update
arrives partway through a trade, only the remaining whole minutes can be
sold. If initial planning crosses a trade boundary, Planner queues a catch-up
when it registers the timer.

**Gateway compatibility.** The independent Enphase Export Limit policy
requires continuous 30-minute feed-in forecast rows. When that control
is enabled, mixed five- and 30-minute feed-in rows or a five-minute-only
feed-in forecast block gateway readiness, battery advice and automatic
discharge. The five-minute battery clock subdivides valid half-hour prices.
It cannot recover a price spike absent from the supplied data.

## Reading the plan

Open the `battery_export` attributes on Current state, Next actions, Decision
summary or Plan health. They show the total count and up to six windows.
Home Assistant attribute size limits can shorten the preview.
The calendar shows the forecast windows, each labelled as a recommendation.
Explain receives the decision, timing,
estimated gain, execution blocker and first three windows’ economics. Diagnostics include the latest decision and
up to 20 entries from the 100-plan decision history.

- **Planned** means the scenario clears the financial margin. The execution
  blocker still applies.
- **Retain** means no feasible alternative cleared the margin.
- **Withheld** means Planner lacks reliable evidence or the profile, override
  or gateway state prevents the comparison.

With execution off, advice is replaced on each refresh. It never creates a command,
pending request, confirmed activity, observed flow or completion record.
A superseded preview does not count as a cancelled or failed device action.
The existing cost estimate and measured savings exclude this hypothetical
change. Realised benefit stays unknown. Even a directional power reading
alone cannot establish the incremental avoided cost of a Planner action.

## How the comparison works

Use the existing battery SOC and profile mappings, usable capacity, minimum
SOC, AC power limits, round-trip efficiency and site limits. Check that the
configured minimum covers any higher device reserve or backup requirement.
Planner does not verify the live reserve, schedule inventory, outage, VPP,
Storm Guard or installer permissions for this simulation. The calculated
discharge rate is an assumption. Verify the configured maximum matches the
installation before relying on the estimate. Battery wear cost defaults to
$0.05 per AC kWh discharged. Adjust it in energy settings.

The comparison uses the configured horizon, including tomorrow when the
forecast extends that far. The default is 12 hours. For each remaining UTC
tariff interval Planner uses the lower solar and upper household forecast
when supplied, plus projected EV, other vehicle and climate demand. Weather
affects the projections through those inputs. It requires healthy continuous
inputs, SOC and profile reported within 15 minutes and uninterrupted Self-Consumption.
The SOC entity must report a percentage unit. The mapped profile must
report an idle or confirmed update status. Pending labels can represent
requested settings, so missing or unsettled status blocks recommendations.
When a sensor provides `sampled_at_utc`, Planner checks that source time even
if Home Assistant received a newer report.
An EV departure can extend the horizon. Planner withholds the comparison if
the extended forecast is degraded and uses the lower of the two confidence
estimates. Both planning modes account for other vehicle reservations and
the strictest shared import limit. The upper demand case reserves the other
chargers’ power. The central case excludes those unconfirmed loads so an
estimated credit cannot rely on another charger remaining active. Likewise,
a current EV or HVAC reading without a known end reserves capacity but cannot
earn projected import credits on its own. Scheduled demand remains included.
If Planner cannot establish that household demand excludes a separately
projected HVAC load or scheduled EV charging, it withholds the comparison
to avoid counting that energy twice. Every contributing block of training history must
show the relevant cleaning, excluding EV charging or subtracting HVAC power.
Older models lack this evidence until retraining.
The comparison splits EV allocations at their actual start and completion
times and uses delivered kWh. The original charging plan keeps peak power
for device and grid checks.
Missing forecasts do not become zero. An unsettled mapped gateway blocks
advice. With gateway control, intervals beyond verified settings or eligible
tariff intent cannot earn assumed export credits. If replenishment in those
intervals could displace valuable solar exports, the comparison deducts that
potential loss at the site limit. Without a gateway mapping only configured site limits are known.

1. Simulate normal Self-Consumption using the same battery physics as the
   rest of Planner. Use the square root of round-trip efficiency on each leg.
2. Compare retention and full-power discharge starting at each interval or
   cooldown boundary. Try every feasible whole minute up to the next
   five-minute boundary. Discard rates exceeding known caps
   under either conservative demand or the central forecast with discretionary
   loads removed. Never assume a gateway
   cap reduces inverter output. Resume ordinary operation after each run.
3. Group paths by stored energy using 100–200 subdivisions of capacity,
   aiming to distinguish a minute of discharge. Keep the exact baseline. This bounded search can miss a better
   duration. It is an estimate, not a guarantee of the global optimum.
4. Compare import bills minus export credits plus wear. Account for PV
   displaced by recharge, curtailment, cheap or negative later imports and
   forecast solar filling new headroom. Discount battery export revenue and
   negative import credits by forecast confidence. Evaluate every candidate
   against central demand and generation as well as conservative forecasts. Both forecasts must clear
   the minimum benefit and import constraints. Report the lower gain. Value remaining deliverable energy at the duration-
   weighted mean of nonnegative import prices. Require at least $0.05 of
   incremental benefit across the horizon. No grid charging or discharge
   restriction is assumed available. Negative feed-in intervals are excluded
   to preserve export protection. Zero feed-in can be worthwhile when later
   imports earn a credit and the full comparison still shows a gain.

Each window's incremental value compares the plan through that window with
the preceding windows alone, followed in both cases by normal operation.
These differences sum to the total. Gross grid revenue includes simultaneous
solar. Only incremental revenue enters the comparison. A negative replacement
import cost means a credit. Net grid power can differ from battery discharge
because of simultaneous loads and generation.

For example, the competing-spikes test starts at 50% of 10 kWh with a 10%
floor, 4 kW discharge, ideal efficiency and no demand. Selling 2 kWh each
at $1.00 and $0.80 beats selling earlier at $0.35. Revenue of $3.60 less
$0.20 wear and $0.80 of remaining energy value gives $2.60 incremental
benefit. In another test selling 2 kWh at $0.70 would force $2.40 of later
imports for a committed load. Retaining the energy wins.

## Companion dependency before automation

The companion's `services.py`, `battery_schedule_editor.py`, `battery_runtime.py`
and `switch.py` expose weekly weekday/time schedules. `enphase_ev.add_schedule`
requires battery write access, checks days, limits and overlaps and creates
an enabled schedule. `validate_schedule` checks the schedule family with
the vendor. It cannot guarantee delivery or expiry. Update and delete use
existing IDs and explicit confirmation. Editing an existing schedule or
enabling a user's switch risks overriding user intent. AI Optimisation can
make these settings read-only. A clock end and a later Home Assistant delete
cannot prevent recurrence after an outage.

The [Planner executor](battery-discharge.md) requires an identity-bound,
device-enforced non-recurring command, hard SOC and site limits, verified
interlocks and cancellation. No weekly schedule is an eligible fallback.

The gateway's `set_export_limit` and `disable_export_limit` control net site
export. Watts, slew in W/s and discharge SOC limits are different quantities.
The reported 7.668 kW discharge plus 0.787 kW solar less 1.835 kW consumption
is consistent with 6.620 kW net export. It does not establish that a 3 kW
site cap modulates battery power or preserves PV. That needs a separately
authorised measurement. See [Export Limit timing](export-limit-timing.md)
for the only gateway writer, readback and cooldown rules.
