"""Per-vehicle charging intent and conservative solar allocations."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime, timedelta
from math import sqrt
from typing import Any

from .enphase_export_limit import owned_feedback_issue
from .ev import slot_pv_and_baseline_kw
from .ev_policy import (
    ENPHASE_PENDING_SECONDS,
    ENPHASE_RESTART,
    GREEN_BATTERY_SHARES,
    GREEN_HOLD_RANGE,
    PowerCapability,
    ev_dwell,
    normal_price_ceiling,
)
from .ev_policy import GREEN as GREEN
from .ev_runtime import timestamp
from .models import ActionAsset, ActionKind, DecisionContext, DecisionSlot, PlanAction
from .planner_ev import _next_ready_by
from .planning_grid import slot_end

MIN_INCREASE_AMPS = 2
AUTO = "automatic"
NOW = "charge_now"
OFF = "off"
VEHICLE_MODES = (AUTO, GREEN, NOW, OFF)
DEDICATED = "dedicated"
GREEN_OPERATION = "green_charge_ev"


def decision_text(desired: dict[str, Any]) -> str:
    """Explain the binding constraint in language suitable for a vehicle device."""
    reason = str(desired.get("charging_reason", "waiting"))
    if detail := desired.get("solar_wait_detail"):
        return str(detail)
    return {
        "green_control_unavailable": "Check Enphase charger mappings and manual mode",
        "green_battery_unavailable": "Waiting for battery charge level",
        "green_forecast_unavailable": "Waiting for a complete forecast within the price ceiling",
        "green_waiting_for_solar": "Surplus solar is below the minimum charging current",
        "green_surplus": "Charging from forecast surplus solar",
        "green_manual_hold": "Respecting the manually selected current for one hour",
        "green_hold_above_limit": "Charging paused because the held current exceeds the charging limit",
        "green_holding": "Holding the confirmed current to avoid another restart",
        "green_small_increase": "Less than 2 A of additional solar current available",
        "green_adjustment_limit": "Daily current adjustment limit reached",
        "ev_mode_off": "Charging is switched off for this vehicle",
        "ev_mode_charge_now": "Charging at the configured maximum until the target is reached",
    }.get(reason, reason.replace("_", " ").capitalize())


def hold_duration(options: Mapping[str, Any]) -> timedelta:
    low, high = GREEN_HOLD_RANGE
    return timedelta(minutes=max(low, min(high, int(options.get("green_hold_minutes", low)))))


def vehicle_ready(context: DecisionContext, mode: str = AUTO) -> bool:
    """An authorised stop needs a confirmed connection but no charge estimate."""
    charge_known = context.current_ev_soc_percent is not None and context.ev_target_soc_percent is not None
    return context.ev_policy_allowed and context.ev_connected is True and (mode == OFF or charge_known)


def _usable_current(cap: PowerCapability | None) -> bool:
    return bool(cap and cap.unit == "A" and float(cap.step).is_integer() and float(cap.origin).is_integer())


def _price_blocked(price: float | None, options: Mapping[str, Any]) -> bool:
    return bool(options.get("ev_price_limit_enabled") and (price is None or price > normal_price_ceiling(options)))


def _battery_unavailable(context: DecisionContext) -> bool:
    soc = context.current_battery_soc_percent
    return bool(context.ev_evidence["has_battery"] and (soc is None or not 0 <= soc <= 100))


def _confirmed_zero_export(context: DecisionContext) -> bool:
    """Ignore curtailed production only when the gateway confirms a settled zero limit."""
    export = context.export_limit or context.ev_evidence.get("green_export_feedback", {})
    feedback = export.get("feedback", {})
    ownership = export.get("ownership", {})
    return bool(
        export.get("feedback_ready")
        and feedback.get("watts") == 0
        and not feedback.get("pending")
        and not ownership.get("pending")
        and owned_feedback_issue(ownership, feedback, None) is None
    )


def _local_start_window(context: DecisionContext, options: Mapping[str, Any]) -> timedelta:
    return ENPHASE_RESTART + green_window(options, restarting=bool(context.ev_charging))


def _forecast_intervals(
    context: DecisionContext,
    minutes: int,
    end: datetime,
    initial_end: datetime | None,
) -> Iterator[tuple[DecisionSlot, datetime, datetime]]:
    """End measured allocations exactly at the initial window boundary."""
    for slot in context.slots:
        start = max(context.created_at, slot.valid_at)
        stop = min(end, slot_end(slot, minutes))
        if stop <= start:
            continue
        if initial_end is not None and start < initial_end < stop:
            yield slot, start, initial_end
            start = initial_end
        yield slot, start, stop


def _surplus(
    context: DecisionContext,
    options: Mapping[str, Any],
    end: datetime,
    *,
    export_window: timedelta | None = None,
) -> list[tuple[datetime, datetime, float | None]]:
    """Allocate the battery's share chronologically, carrying unused capacity forward."""
    evidence = context.ev_evidence
    priority = options.get("green_priority", "battery_first")
    share = GREEN_BATTERY_SHARES[priority]
    cap: PowerCapability | None = evidence.get("power_capability")
    capacity = float(options["battery_usable_capacity_kwh"]) if evidence["has_battery"] else 0.0
    soc = context.current_battery_soc_percent
    remaining = capacity * (1 - (soc or 0) / 100)
    efficiency = sqrt(float(options["battery_round_trip_efficiency_percent"]) / 100)
    other = evidence["green_other_kw"]
    grid = evidence.get("green_grid_kw")
    battery = evidence.get("green_battery_kw")
    # While exporting, a tapering battery can leave real headroom even at 99%.
    # Carry the observed taper through the initial hold only.
    # Production under zero export follows demand and cannot bound available PV.
    zero_export = _confirmed_zero_export(context)
    live = None if zero_export else evidence.get("live_surplus_kw")
    included = evidence.get("green_included_kw", 0.0) if context.ev_charging else 0.0
    rows: list[tuple[datetime, datetime, float | None]] = []
    taper = evidence["has_battery"] and priority == "battery_first" and battery is not None and battery < 0
    net_solar_kw = evidence.get("green_net_solar_kw")
    verified_export = (
        not zero_export and evidence["has_battery"] and soc == 100 and battery is not None and net_solar_kw is not None
    )
    # Sharing is a preference, while the conservative forecast is a ceiling.
    # Only a coherent non-importing site with a charging battery can demonstrate
    # that the battery is currently absorbing solar that could be shared.
    shared_live = None
    if (
        export_window is not None
        and priority == "shared"
        and not zero_export
        and evidence["has_battery"]
        and remaining > 0
        and battery is not None
        and battery < 0
    ):
        shared_live = evidence.get("green_shared_solar_kw")
    measured_window = verified_export or shared_live is not None
    window = export_window if measured_window and export_window is not None else _local_start_window(context, options)
    initial_end = context.created_at + window if measured_window or taper else None
    for slot, start, stop in _forecast_intervals(context, options["planning_interval_minutes"], end, initial_end):
        initial = initial_end is not None and start < initial_end
        use_export = initial and verified_export and remaining == 0
        # Choose the forecast before projecting battery depletion. A deficit
        # in the conservative bounds must not preempt verified solar export.
        pv, load = slot_pv_and_baseline_kw(slot, use_forecast_bounds=not use_export)
        if pv is None or load is None or slot.import_price is None or _price_blocked(slot.import_price, options):
            rows.append((start, stop, None))
            continue
        available = pv - load
        if use_export:
            # Export already excludes battery charging. Reserve measured
            # absorption against the forecast only, even at rounded 100% SOC.
            assert battery is not None and net_solar_kw is not None
            available = min(available - max(0.0, -battery), max(0.0, net_solar_kw + included))
        elif start == context.created_at:
            if zero_export and (gross := evidence.get("ai_load_at_capture_kw")) is not None:
                available = min(available, pv - gross + included)
            elif live is not None:
                available = min(available, live)
        # Neither source proves that planned loads have started drawing.
        available -= slot.projected_hvac_load_kw + other
        hours = (stop - start).total_seconds() / 3600
        if available < 0:
            remaining = min(capacity, remaining - available * hours / efficiency)
        available = max(0.0, available)
        # A battery can fill partway through a slot. Reserve its initial power
        # for the whole slot rather than spreading the remaining kWh evenly.
        reserved_kw = min(available * share, options["battery_max_charge_kw"]) if remaining > 0 else 0.0
        if initial and shared_live is not None and remaining > 0:
            # Apply the 50/50 target to expected surplus before the uncertainty
            # margin. Never exceed the lower PV / upper load budget in any slot.
            expected_pv, expected_load = slot_pv_and_baseline_kw(slot, use_forecast_bounds=False)
            if expected_pv is not None and expected_load is not None:
                budget = min(expected_pv - expected_load, shared_live) - slot.projected_hvac_load_kw - other
                target = max(0.0, budget) * (1 - share)
                reserved_kw = min(reserved_kw, max(0.0, available - target))
        tapered_charge = None
        if initial and taper and not use_export:
            assert battery is not None
            # Absorption can persist at rounded 100% SOC or exceed the configured rate.
            # Only proven headroom permits lowering the nominal battery reserve.
            if not zero_export and grid is not None and grid < included:
                tapered_charge = -battery
                reserved_kw = available + grid - included
            reserved_kw = min(available, max(reserved_kw, -battery))
        surplus_kw = available - reserved_kw
        # Return any unused EV share, including power below its minimum, to the battery.
        ev_kw = cap.power(min(options["ev_charge_rate_kw"], surplus_kw)) if cap else 0.0
        charge_kw = min(options["battery_max_charge_kw"], max(0.0, available - ev_kw))
        if tapered_charge is not None:
            charge_kw = min(charge_kw, tapered_charge)
        remaining = max(0.0, remaining - charge_kw * hours * efficiency)
        rows.append((start, stop, surplus_kw))
    return rows


def _minimum(
    rows: list[tuple[datetime, datetime, float | None]],
    start: datetime,
    until: datetime,
) -> float | None:
    """Prove elapsed coverage across partial, irregular and tariff-split slots."""
    cursor = start
    minimum = float("inf")
    for begins, ends, value in rows:
        if ends <= cursor:
            continue
        if begins > cursor or value is None:
            break
        minimum = min(minimum, value)
        cursor = ends
        if cursor >= until:
            return minimum
    return None


def green_window(options: Mapping[str, Any], *, restarting: bool) -> timedelta:
    """Minimum Green window to advertise, validate and acquire."""
    return max(hold_duration(options) + (ENPHASE_RESTART if restarting else timedelta(0)), ev_dwell(options))


def _current_allocation(context: DecisionContext, start: datetime) -> tuple[float | None, int]:
    """Apply the active current and adjustment budget to immediate charging decisions."""
    cap: PowerCapability | None = context.ev_evidence.get("power_capability")
    previous = cap.current * cap.kw_per_unit if cap and context.ev_charging and start == context.created_at else None
    return previous, int(context.ev_evidence.get("green_remaining", 24))


def green_capacities(context: DecisionContext, options: Mapping[str, Any]) -> list[float]:
    """Share feasible whole-step power for each potential start without exposing entity IDs."""
    duration = green_window(options, restarting=bool(context.ev_charging))
    minutes = int(options["planning_interval_minutes"])
    rows = _surplus(context, options, slot_end(context.slots[-1], minutes))
    capacities = []
    for slot in context.slots:
        start = max(context.created_at, slot.valid_at)
        value = _minimum(rows, start, start + duration)
        previous, remaining = _current_allocation(context, start)
        rate, _ = _green_rate(context, options, start, value, previous, remaining)
        capacities.append(round(rate, 4))
    return capacities


def _green_rate(
    context: DecisionContext,
    options: Mapping[str, Any],
    start: datetime,
    available: float | None,
    previous: float | None,
    remaining: int,
) -> tuple[float, str]:
    evidence = context.ev_evidence
    cap: PowerCapability | None = evidence.get("power_capability")
    if cap is None or not _usable_current(cap):
        return 0.0, "green_control_unavailable"
    if _battery_unavailable(context):
        return 0.0, "green_battery_unavailable"
    # Validate the observed setting against the charger. The planning limit
    # constrains the next setpoint, which may need to be lower.
    if previous and abs(cap.power(previous) - previous) > 1e-6:
        return 0.0, "green_control_unavailable"
    if previous is not None and start < (timestamp(evidence.get("green_hold_until")) or start):
        if previous > options["ev_charge_rate_kw"] + 1e-6:
            return 0.0, "green_hold_above_limit"
        return previous, "green_manual_hold" if evidence.get("external_hold") else "green_holding"
    if available is None or evidence.get("load_fallback", {}).get("fallback_applied"):
        return 0.0, "green_forecast_unavailable"
    if start == context.created_at and (deficit := evidence.get("green_deficit_kw")):
        # After the hold, reduce by the sustained deficit even if the forecast is optimistic.
        available = min(available, max(0.0, (previous or 0.0) - deficit))
    rate = cap.power(min(options["ev_charge_rate_kw"], available))
    if not rate:
        return 0.0, "green_waiting_for_solar"
    if previous and previous != rate:
        if remaining <= 0:
            return (previous if previous < rate else 0.0), "green_adjustment_limit"
        if previous < rate < previous + MIN_INCREASE_AMPS * cap.kw_per_unit - 1e-8:
            return previous, "green_small_increase"
    return rate, "green_surplus"


def mode_action(
    context: DecisionContext,
    options: Mapping[str, Any],
    mode: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    initial_soc: float | None = None,
) -> PlanAction:
    """Build an EV action with the same allocations, limits and leases as an ordinary schedule."""
    now = context.created_at
    begins = max(now, start or now)
    ready = _next_ready_by(now, context.ev_ready_by or options["default_ready_by"], context.local_timezone)
    duration = hold_duration(options)
    # Forecast the pending number receipt separately from Manual handover.
    # Keep signed windows and existing leases unchanged.
    start_window = _local_start_window(context, options)
    if end is None and mode == GREEN and context.ev_charging is False and context.ev_evidence.get("tracked_amps"):
        start_window += timedelta(seconds=ENPHASE_PENDING_SECONDS)
    horizon = end or (ready + start_window if mode == GREEN else max(ready, begins + duration))
    evidence = context.ev_evidence
    cap: PowerCapability | None = evidence.get("power_capability")
    soc = float(context.current_ev_soc_percent or 0) if initial_soc is None else initial_soc
    target = float(context.ev_target_soc_percent or 0)
    soc_per_kwh = float(evidence.get("ai_soc_per_kwh", options["ev_soc_per_kwh"]))
    max_kw = float(options["ev_charge_rate_kw"])
    manual = next((o for o in context.active_overrides if o.kind == "manual_ev_charging"), None)
    if mode not in (GREEN, NOW):
        mode = OFF
    timed = manual if manual and manual.reason == "charge_now" and mode != OFF else None
    if timed:
        mode = NOW
    allow = mode != OFF and vehicle_ready(context)
    keep = bool(allow and soc >= target and mode == GREEN and options.get("ev_keep_charger_on"))
    reason = "ev_mode_off" if mode == OFF else "ev_target_reached"
    slots = context.slots
    minutes = int(options["planning_interval_minutes"])
    held = timestamp(evidence.get("green_hold_until"))
    preserve = False
    if manual and manual.reason == "manual_stop":
        allow, keep, reason = False, False, "ev_manual_stop_override"
    elif (
        allow
        and mode == GREEN
        and context.ev_charging
        and soc < target
        and evidence.get("green_supported")
        and evidence.get("startup_meter_gap")
        and not evidence.get("vehicle_suspended")
        and not _battery_unavailable(context)
        and slots
        and not _price_blocked(slots[0].import_price, options)
    ):
        # Keep the original lease and reservation. A meter gap cannot establish
        # a new solar allocation or justify an amp change.
        allow, preserve, reason = False, True, "green_holding"
    elif allow and (not evidence.get("green_supported") or not _usable_current(cap)):
        allow, keep, reason = False, False, "green_control_unavailable"
    elif allow and mode == GREEN and _battery_unavailable(context):
        allow, keep, reason = False, False, "green_battery_unavailable"
    elif allow and mode == GREEN and (not slots or _price_blocked(slots[0].import_price, options)) and begins == now:
        allow, keep, reason = False, False, "green_forecast_unavailable"
    elif allow and mode == GREEN and held and begins < held and not context.ev_charging and soc < target:
        # A temporary loss of charging feedback does not end a confirmed hold.
        allow, preserve = False, True
        reason = "green_manual_hold" if evidence.get("external_hold") else "green_holding"
    elif evidence.get("vehicle_suspended") and not keep:
        allow, reason = False, "ev_vehicle_suspended"
    elif keep:
        reason = "ev_keep_charger_on_for_preconditioning"
    rows = (
        _surplus(
            context,
            options,
            horizon,
            export_window=start_window if begins == now and end is None else None,
        )
        if mode == GREEN and allow and not keep
        else []
    )
    prior_kw, remaining = _current_allocation(context, begins)
    selected_kw = 0.0
    until = begins
    allocations: list[dict[str, Any]] = []
    finish = None
    wait_detail = None
    surplus = None
    current_kw = 0.0
    departure_soc = soc
    for slot in slots:
        at = max(begins, slot.valid_at)
        stop = min(horizon, slot_end(slot, minutes))
        while at < stop and allow and soc < target:
            if at >= until:
                if mode == GREEN:
                    if end is None and at >= ready:
                        break
                    # A provider window authorises one fixed current. Locally
                    # scheduled holds can change even inside a forecast slot.
                    window = start_window if at == begins or not prior_kw else duration
                    until = held if held and at < held and prior_kw else end or at + window
                    value = _minimum(rows, at, until)
                    selected_kw, why = _green_rate(context, options, at, value, prior_kw, remaining)
                    if at == begins:
                        surplus, reason = value, why
                        if why == "green_waiting_for_solar":
                            assert cap is not None and value is not None
                            minimum = cap.minimum * cap.kw_per_unit
                            if value < minimum:
                                limiting = next(max(at, left) for left, right, kw in rows if right > at and kw == value)
                                delay = (limiting - now).total_seconds() / 60
                                wait_detail = (
                                    f"Waiting for {minimum:.3f} kW across the charging window. "
                                    f"The limiting interval starts in {delay:.0f} min "
                                    f"with {value:.3f} kW available"
                                )
                    elif end:
                        selected_kw = current_kw if selected_kw >= current_kw else 0.0
                    if prior_kw and selected_kw and selected_kw != prior_kw:
                        remaining -= 1
                    prior_kw = selected_kw or None
                else:
                    assert cap is not None
                    selected_kw = cap.power(max_kw)
                    until, reason = horizon, "ev_mode_charge_now"
            if not selected_kw or mode == GREEN and _price_blocked(slot.import_price, options):
                until = at
                break
            if at == begins:
                current_kw = selected_kw
            slot.project_load(ev_kw=selected_kw)
            boundary = min(until, stop)
            hours = min((boundary - at).total_seconds() / 3600, (target - soc) / (selected_kw * soc_per_kwh))
            added = hours * selected_kw * soc_per_kwh
            departure_soc += min(hours, max(0, (ready - at).total_seconds() / 3600)) * selected_kw * soc_per_kwh
            soc += added
            if soc >= target - 1e-9:
                soc = target
                boundary = at + timedelta(hours=hours)
                finish = boundary.isoformat()
            allocations.append(
                {
                    "valid_at": at.isoformat(),
                    "interval_start": at.isoformat(),
                    "interval_end": boundary.isoformat(),
                    "charge_kw": selected_kw,
                    "physical_power_kw": selected_kw,
                    "energy_kwh": selected_kw * hours,
                    "added_soc_percent": added,
                    "import_price": slot.import_price,
                    "allocation_source": mode,
                }
            )
            at = boundary
    if keep:
        assert cap is not None
        current_kw = cap.power(min(cap.current * cap.kw_per_unit, max_kw))
        slots[0].project_load(ev_kw=max_kw, reserve_only=True)
    desired: dict[str, Any] = {
        "vehicle_mode": mode,
        "vehicle_key": context.ev_vehicle_id or DEDICATED,
        "charging_required_now": current_kw > 0,
        "charging_reason": reason,
        "charging_observed": context.ev_charging,
        "projected_load_kw_now": max_kw if keep else current_kw,
        "target_soc_percent": context.ev_target_soc_percent,
        "ready_by_utc": ready.isoformat(),
        "preserve_current": preserve,
        "ready_by": context.ev_ready_by,
        "keep_charger_on": keep,
        "allocated_slots": allocations,
        "max_attainable_soc_percent": round(departure_soc, 3) if context.current_ev_soc_percent is not None else None,
        "infeasible": mode != OFF and departure_soc + 1e-6 < target,
        "soc_per_kwh": soc_per_kwh,
        "optimization": {
            "strategy": mode,
            "estimated_completion": finish,
            "green_priority": options.get("green_priority", "battery_first"),
            "hold_until": evidence.get("green_hold_until"),
            "remaining_adjustments": evidence.get("green_remaining"),
        },
        "forecast_surplus_kw": surplus,
        "price_limit": normal_price_ceiling(options)
        if mode == GREEN and options.get("ev_price_limit_enabled")
        else None,
    }
    if wait_detail:
        desired["solar_wait_detail"] = wait_detail
    if current_kw and cap:
        desired["observed_amps"] = cap.current
        desired["enphase_restart"] = bool(
            begins == now and context.ev_charging and cap.setpoint(current_kw) != cap.current
        )
        desired["power_limit"] = {
            "entity_id": cap.entity_id,
            "unit": cap.unit,
            "value": cap.setpoint(current_kw),
            "physical_power_kw": current_kw,
        }
    if keep:
        desired["allocation_run_end"] = slot_end(slots[0], minutes).isoformat()
    elif current_kw:
        if mode == NOW:
            deadline = timed.expires_at if timed and timed.expires_at else begins + timedelta(hours=1)
            desired["charge_now_until"] = deadline.isoformat()
        else:
            desired["green_other_kw"] = evidence["green_other_kw"]
            desired["green_adjustment"] = desired["enphase_restart"]
            run_end = begins
            for allocation in allocations:
                if allocation["interval_start"] != run_end.isoformat() or allocation["charge_kw"] < current_kw:
                    break
                run_end = datetime.fromisoformat(allocation["interval_end"])
            # A hold restricts adjustments. It only ends the lease if the forecast
            # cannot support the same current beyond it, or the driver intervened.
            if held and begins < held and (surplus is None or evidence.get("external_hold")):
                run_end = min(run_end, held)
            desired["allocation_run_end"] = run_end.isoformat()
    return PlanAction(
        f"{context.plan_id}-ev-{mode}-{begins.isoformat()}",
        context.plan_id,
        begins,
        min(horizon, begins + timedelta(minutes=minutes)),
        ActionAsset.EV,
        ActionKind.EV_SCHEDULE,
        desired,
        ["charger_connected", "grid_import_limit"],
        [reason],
        None,
        context.forecast_confidence,
    )
