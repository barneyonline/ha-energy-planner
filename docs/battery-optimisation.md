# Enphase battery optimisation

Use **Enphase Battery Import Control** to compare grid charging and
preserving stored energy with ordinary Self-Consumption. **Enphase Battery
Export Control** adds sales. With both switches enabled Planner can compare
buying for later resale, selling ahead of negative import prices and retaining
energy for the evening. The same local calculation runs with either decision
source. AI cannot directly issue battery schedule commands.

## Before enabling automatic control

**Upgrade warning.** Existing automatic discharge permissions carry over.
At a compatible site, Planner can temporarily suspend all three schedule
families and replace the window of a user schedule. Review the permissions
below before upgrading. Leave them off for advice only.

**Weekly schedules can recur.** Energy Manager for Enphase supports weekday
schedules without device-enforced expiry. If Home Assistant, the cloud or
the device is unavailable during cleanup, check the Enphase app before the
same weekday returns. A temporary window may still run and suspended
schedules may still be off.

Start in Review. Map battery SOC, profile and any configured gateway export
limit to the same Energy Manager entry. Use the site time zone in Home
Assistant. Check usable capacity, AC charge and discharge ratings, efficiency
and grid limits against the installation. Planner checks configured ratings
against device maxima when available. The higher of the live backup reserve
and shutdown level sets a floor. Planner leaves those settings unchanged.

| Planner switch | Advanced energy permission | Enphase operation |
|---|---|---|
| Import | Allow automatic battery grid charging | Charge From Grid |
| Import | Allow automatic battery discharge restriction | Restrict Battery Discharge |
| Export | Allow automatic battery discharge to grid | Discharge To Grid |

Arm Automatic Control for execution. Export also requires **Export Limit
Control** and its independent write checks. If AI Optimisation locks the
schedule switches, **Profile Control** permission allows Planner to request
Self-Consumption first. Planner checks access again after the change. A
persistent lock still blocks the operation. A charging schedule can enable
grid charging and cause Enphase to record its grid charging disclaimer
acknowledgement. Planner leaves grid mode and EV schedules alone. Enphase
and site equipment enforce live electrical limits.

## Companion requirements

Use a version of Energy Manager for Enphase that supports the battery
schedule actions added in [change #1150](https://github.com/barneyonline/ha-energy-manager-for-enphase/pull/1150).
Planner calls `enphase_ev.refresh_battery_schedules` for the mapped entry.
The response must cover all three families, include current settings and
support tracked creation. The optional schedule inventory sensors are
unnecessary. A missing action, stale or incomplete inventory, uncertain
pending state or unconfirmed write access prevents takeover. Advice can
still be available.

Keep the relevant schedule switches, Charge From Grid master, reserve,
shutdown level, grid mode, storm alert, battery status, grid power and
battery power available. Enable the directional power sensor for each
operation you want to automate. Grid charging needs force-schedule support.
Planner also checks `validate_schedule`, `add_schedule`, `update_schedule`
and `delete_schedule` in the same integration. Once Self-Consumption is
active, Planner checks eligibility by family before pricing automatic
operations and again before takeover. An outage, active storm
protection, conflicting grid services commitment or incomplete event data
can prevent execution.

If the blocker mentions grid services, check the VPP events option in
Energy Manager. Disabled polling can leave enrollment unknown. Planner
requires confirmed nonparticipation or a current, complete event list for
an enrolled site. Confirmed nonparticipants need no event feed.

## How a plan is selected

The household default changes from 12 to 24 hours. Saved 12-hour values
also become 24, including deliberate selections. Other horizons remain
unchanged. Change the horizon in advanced planning settings (1–48 hours).
Forecast coverage may be shorter. A gap ends the usable comparison and
missing EV departure coverage can withhold it. An old or unsafe source can
still block control. The five-minute battery clock respects actual price
boundaries. It cannot reconstruct a five-minute spike from half-hour prices.

The bounded search keeps representative storage levels and the ordinary
self-consumption baseline. It compares central, high-demand and high-solar
outcomes, reflecting the supplied forecast spread for the opposite case.
It uses configured AC power, the square root of round-trip efficiency each
way, incremental wear per discharged kWh, displaced solar credits, site
limits and uncertainty. It can miss a better sequence. Flexible demand
uses a shared planning buffer (default 10% when battery optimisation is on).
The household's other commitments take priority.

At least 5¢ of incremental benefit must survive the scenarios. Additional
stored energy alone cannot justify buying. Buying 10 kWh at 10¢ costs $1.
With 90% efficiency, avoiding 9 kWh at 30¢ saves $2.70 before costs. With
5¢ wear per discharged kWh the net benefit is $1.25, assuming unchanged
solar and other loads. Negative prices are evaluated with the same rules.
Planner does not purchase for emergency preparedness.

## Reading the result

**Battery Optimisation** reports the strategy and a bounded preview.
**Battery Optimisation Forecast Benefit** uses the configured currency for
the effective horizon. A hold has zero benefit. Missing evidence has no
numeric value. Calendar recommendations are forecasts. A confirmed schedule
establishes device settings, while observed power provides separate evidence
of activity. Explain includes timing, financial reasons and blockers.
Hypothetical revenue never enters measured savings.

### Troubleshooting automatic control

Check the **Battery Optimisation** attributes after the next refresh.
Detailed checks run for authorised operations. A profitable forecast alone
does not grant control.

| Attribute | What to check |
|---|---|
| `schedule_inventory_verified`, `blocker` | Check the mapped site, access, current readings and shared protections first. |
| `existing_disabled_schedules`, `schedule_management` | Inspect the disabled count and the strategy for each family, shown as `create`, `temporary_override` or `blocked`. |
| `profile_transition_required` | Check whether Planner needs permission to select Self-Consumption. |
| `charge_from_grid_available`, `restrict_battery_discharge_available`, `discharge_to_grid_available` | Check which operations can enter the automatic plan. Review mode keeps them off. |
| `execution_blockers` | Look up the affected family, using `cfg` for charging, `rbd` for preservation and `dtg` for export. |
| `telemetry_verification`, `schedule`, `last_outcome`, `recovery` | Compare the verification method and scheduled window with the observed outcome and any recovery message. |

## Ownership and recovery

Planner saves the original settings and schedule details before takeover.
It prepares the next operation up to five minutes ahead, uses the local
weekday and skips ambiguous clock changes. It budgets time for switching,
readback and activation. A profitable schedule needs at least another 5¢
benefit to justify discretionary replacement.

Energy Manager switches a whole family together. Planner can temporarily
suspend enabled families while leaving their rows in place. A disabled
record alone does not block control.

- **Empty target family.** Planner saves a unique operation key before calling
  `enphase_ev.add_schedule` with owner `ha_energy_planner`. A refreshed
  inventory must confirm the tracked identity, completed settings write
  and unchanged window. A matching time or an inferred ID cannot prove
  ownership. Planner withdraws its own record before replacing it.
- **One restorable record.** Planner can temporarily update the existing
  record under its original ID, including when the family was disabled.
  It switches the family off before editing and restoring the window.
  Cleanup restores the original settings unless superseded by a user edit.
- **Unsafe replacement.** Multiple records in the target family, a required
  read-only switch, an unrepresentable original limit or an overlap with a
  preserved window can block the operation. Include disabled schedules when
  checking for conflicts, even across midnight. Other families can still
  qualify independently.

Planner checks a fresh inventory between changes and retains uncertain
writes across restart. A manual change can suspend control. Review the
Enphase app before using **Resume control** for Enphase. Removing the last
permission triggers cleanup. Resolve any Home Assistant repair issue before
removing Planner. Verify the weekday, time, limit, enabled switches, grid
charging and profile in Enphase if recovery stalls.

## Checking delivery

Planner accepts directional measurement windows up to six minutes. A
five-minute average can include activity from before the start. Planner
waits for a qualifying interval and checks SOC alongside measured battery
power from the grid, to the grid or to the home. For preservation it looks
for demand supplied from the grid with no battery supply to the home.
Consistent recent solar, grid, battery and SOC readings can extend the
wait for delayed counters. Aggregate readings alone cannot confirm delivery.
Planner withdraws the schedule at the end of its window. It can match a
delayed final counter against a saved in-window reading for up to one more
minute without extending the operation.

If observed charging or export is weaker than expected, Planner reprices
the remaining window and competing choices at the reduced rate. It keeps
the configured power limits for safety checks. Missing confirmation can
end the operation and prevent a retry within that window.

## Validation and limits

The battery search takes the EV and climate allocations from the household
plan as commitments. It can change the battery operation around those loads.
It does not search every combination of EV, climate and battery schedules.
The final comparison replays the selected windows with integer SOC targets.
The initial forecast assumes rated power until a target or time boundary is reached.

Run `python3 scripts/benchmark_battery.py` in the development container to
repeat the synthetic load, solar and price-spike benchmark. One local Docker
run took 1.06 seconds for 24 hours and 2.34 seconds for 48 hours. Process peak
resident memory reached 27,344 KiB and 30,544 KiB respectively. Timing on a
Home Assistant host can vary.

The tests use simulated schedules and observations. They include a comparison
with exhaustive minute-by-minute choices for two purchase intervals and one
demand interval. They do not establish site-specific activation time, charge
or discharge rates, SOC limit behaviour or recovery from a vendor outage.
