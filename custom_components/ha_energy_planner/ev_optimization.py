"""Bounded deterministic EV search with one physical and economic simulator.

No Home Assistant I/O, speculative battery dispatch, or shared-EV scheduling.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import sqrt
from statistics import median
from typing import Any, NotRequired, TypedDict

from .ev import ChargeEconomics, EVChargeAllocation, EVChargeSchedule
from .ev_policy import finite, strategy
from .ev_runtime import timestamp
from .export_limit_policy import assumed_export_limit_watts, capped_export
from .models import DecisionContext
from .planning_grid import slot_end as interval_end

MAX_EVALUATIONS = 2000
_SOC_BAND_BOUNDARIES = (0, 60, 80, 90, 100)
_SOC_BAND_STARTS = _SOC_BAND_BOUNDARIES[:-1]
_SOC_BANDS = tuple((end, str(start)) for start, end in zip(_SOC_BAND_STARTS, _SOC_BAND_BOUNDARIES[1:], strict=True))


class StartCandidate(TypedDict):
    start: str
    conservative_completion: str | None
    estimated_cost: float
    projected_soc: float


class StartComparison(TypedDict):
    decision: str
    reason: str
    start_now: StartCandidate | None
    wait: StartCandidate | None
    start_now_saving_min: float | None
    start_now_saving_max: float | None


class EVDecisionEvidence(TypedDict):
    """Version-independent factual evidence shared by actions and presentation."""

    cost_estimates_degraded: NotRequired[bool]
    start_comparison: NotRequired[StartComparison]
    strategy: str
    search_status: str
    candidate_evaluations: int
    search_limit: int
    action_limit: int
    remaining_actions: int
    capacity_excluded_slots: int
    forecast_complete_to_ready_by: bool
    expected_completion: str | None
    conservative_completion: str | None
    latest_validated_start: str | None
    readiness_margin_minutes: float | None
    readiness_buffer_minutes: float
    projected_departure_soc: float
    maximum_recoverable_soc: float
    delivery_status: str
    charging_model_source: str
    charging_model_observed_minutes: float
    modelled_incremental_cost: float
    estimated_grid_carbon_g: float
    battery_cost_reason: str
    terminal_energy_value: float
    emergency_policy: str
    emergency_spend_used: float
    emergency_budget_remaining: float
    planned_emergency_extra: float
    schedule_change_reason: str
    retained_schedule_saving: float | None
    planned_transitions: int
    readiness_dwell_exceptions: int
    physical_power_by_time: dict[str, float]
    allocation_intervals: dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ChargeSlot:
    index: int
    start: datetime
    end: datetime
    power_kw: float
    import_price: float
    normal_price: bool
    daylight: bool
    hours: float
    carbon_intensity: float
    economics: ChargeEconomics


@dataclass(slots=True)
class Simulation:
    schedule: EVChargeSchedule
    powers: dict[int, float]
    cost: float
    scenario_costs: tuple[float, ...]
    carbon: float
    extra: float
    completion: datetime | None
    expected_completion: datetime | None
    transitions: int
    terminal_value: float
    battery_reason: str
    daylight_energy: float
    dwell_violations: int


def _start_candidate(result: Simulation | None, slots: Mapping[int, ChargeSlot]) -> StartCandidate | None:
    if result is None:
        return None
    return {
        "start": slots[next(iter(result.powers))].start.isoformat(),
        "conservative_completion": result.completion.isoformat() if result.completion else None,
        "estimated_cost": round(result.cost, 4),
        "projected_soc": round(result.schedule.scheduled_soc_percent, 3),
    }


def _paired_start_savings(now: Simulation | None, wait: Simulation | None) -> list[float]:
    """Compare costs using the same battery assumptions for both schedules."""
    if now is None or wait is None or now.schedule.infeasible or wait.schedule.infeasible:
        return []
    return [
        round(later_cost - now_cost, 4)
        for now_cost, later_cost in zip(now.scenario_costs, wait.scenario_costs, strict=True)
    ]


@dataclass(frozen=True, slots=True)
class _ChargeBand:
    endpoint: float
    fraction: float
    conservative_rate: float
    expected_rate: float


@dataclass(frozen=True, slots=True)
class _ChargeCurve:
    bands: tuple[_ChargeBand, ...]
    measured: bool
    observed_minutes: float


def _charge_model_row(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _charge_model_count(row: Mapping[str, Any], key: str) -> float:
    value = row.get(key)
    return value if isinstance(value, (int, float)) else 0


def _charge_curve(context: DecisionContext, fallback: float) -> _ChargeCurve:
    model = _charge_model_row(context.ev_evidence.get("performance"))
    aggregate = _charge_model_row(model.get("aggregate"))
    model_bands = {key: _charge_model_row(row) for key, row in _charge_model_row(model.get("bands")).items()}
    observed_minutes = _charge_model_count(aggregate, "minutes")
    bands = []
    for endpoint, key in _SOC_BANDS:
        band = model_bands.get(key, {})
        sessions, minutes = _charge_model_count(band, "sessions"), _charge_model_count(band, "minutes")
        rate_row = band if sessions >= 3 and minutes >= 60 else aggregate
        # Preserve the original delivery selection for unordered legacy values such as NaN.
        delivery_row = aggregate if sessions < 3 or minutes < 60 else band
        rate = finite(rate_row.get("soc_per_kwh")) if _charge_model_count(rate_row, "minutes") >= 60 else None
        delivery_minutes = _charge_model_count(delivery_row, "minutes")
        fraction = finite(delivery_row.get("delivery_fraction")) if delivery_minutes >= 60 else None
        if rate is None or rate <= 0:
            conservative = expected = fallback
        else:
            # Do not extrapolate favourable efficiency into an unobserved band.
            expected = min(rate, fallback / 0.9) if rate_row is aggregate else rate
            conservative = expected * 0.9
        bands.append(_ChargeBand(endpoint, min(max(fraction if fraction is not None else 1, 0), 1),
                                 conservative, expected))
    measured = observed_minutes >= 60 or any(
        _charge_model_count(row, "minutes") >= 60 and _charge_model_count(row, "sessions") >= 3
        for row in model_bands.values()
    )
    return _ChargeCurve(tuple(bands), measured, observed_minutes)


def _charge_interval(
    curve: tuple[_ChargeBand, ...],
    soc: float,
    target: float,
    power: float,
    hours: float,
    *,
    expected: bool = False,
) -> tuple[float, float, float]:
    """Integrate delivered power and efficiency through learned SOC bands."""
    energy = duration = 0.0
    for band in curve:
        endpoint = min(band.endpoint, target)
        if endpoint <= soc:
            continue
        delivered_power = power * band.fraction
        if delivered_power <= 0:
            break
        # Floating-point integration can leave SOC just below the previous boundary.
        rate_band = curve[bisect_right(_SOC_BAND_STARTS, soc, lo=1) - 1]
        rate = rate_band.expected_rate if expected else rate_band.conservative_rate
        segment = min(max(hours - duration, 0), (endpoint - soc) / rate / delivered_power)
        used = segment * delivered_power
        soc += used * rate
        energy += used
        duration += segment
        if duration >= hours - 1e-9:
            break
    return soc, energy, duration


def _battery_simulator(
    context: DecisionContext,
    options: Mapping[str, Any],
    interval: timedelta,
    scenario: str | None = None,
    *,
    export_limits: Mapping[datetime, float | None] | None = None,
) -> Callable[[Mapping[int, float]], tuple[float, float, str]]:
    """Prepare invariant forecast data once for one synchronous search."""
    capacity = finite(options.get("battery_usable_capacity_kwh")) or 0.0
    charge_limit = finite(options.get("battery_max_charge_kw")) or 0.0
    discharge_limit = finite(options.get("battery_max_discharge_kw")) or 0.0
    soc = finite(context.current_battery_soc_percent)
    observed = context.current_enphase_profile
    self_consumption = bool(
        scenario == "self_consumption" or observed and observed == context.enphase_self_consumption_profile
    )
    backup = bool(scenario == "backup" or observed and observed == context.enphase_full_backup_profile)
    if capacity <= 0 or soc is None or not (self_consumption or backup):
        return lambda _energy: (0.0, 0.0, "battery_profile_or_model_unavailable")
    efficiency = sqrt(min(max(float(options.get("battery_round_trip_efficiency_percent", 90)) / 100, 0.01), 1))
    floor = capacity * max(float(options.get("battery_min_soc_percent", 0)), 0) / 100
    stored = capacity * soc / 100
    valid = [slot for slot in context.slots if interval_end(slot, interval.total_seconds() / 60) > context.created_at]
    if not valid or any(
        any(finite(v) is None for v in (s.import_price, s.export_price, s.pv_forecast_kw, s.baseline_load_forecast_kw))
        for s in valid
    ):
        return lambda _energy: (0.0, 0.0, "battery_forecast_incomplete")
    final_start = valid[-1].valid_at + interval - timedelta(hours=3)
    prices = [
        float(s.import_price or 0) for s in valid if s.valid_at >= final_start and float(s.import_price or 0) >= 0
    ]
    terminal_value = median(prices) * efficiency if prices else 0.0
    rows = []
    for index, slot in enumerate(context.slots):
        hours = max((interval_end(slot, interval.total_seconds() / 60)
                     - max(slot.valid_at, context.created_at)).total_seconds() / 3600, 0)
        if hours <= 0:
            continue
        net = (
            float(slot.baseline_load_forecast_kw or 0) + slot.projected_hvac_load_kw - float(slot.pv_forecast_kw or 0)
        ) * hours
        export_limit = (export_limits or {}).get(slot.valid_at)
        rows.append((index, net, charge_limit * hours, discharge_limit * hours,
                     float(slot.import_price or 0), float(slot.export_price or 0),
                     export_limit * hours if export_limit is not None else None))

    def simulate(energy: Mapping[int, float]) -> tuple[float, float, str]:
        current_stored = stored
        cost = 0.0
        for index, base_net, charge_cap, discharge_cap, import_price, export_price, export_cap in rows:
            net = base_net + energy.get(index, 0.0)
            if net < 0:
                charged = min(-net, charge_cap, max(capacity - current_stored, 0) / efficiency)
                current_stored += charged * efficiency
                net += charged
            elif self_consumption:
                discharged = min(net, discharge_cap, max(current_stored - floor, 0) * efficiency)
                current_stored -= discharged / efficiency
                net -= discharged
            if net < 0 and export_cap is not None:
                net = -capped_export(-net, export_cap)
            cost += net * (import_price if net >= 0 else export_price)
        return cost - max(current_stored - floor, 0) * terminal_value, terminal_value, "observed_profile_simulation"

    return simulate


def optimise_ev(
    context: DecisionContext,
    options: Mapping[str, Any],
    *,
    target: float,
    ready_by: datetime,
    earliest_start: datetime,
    charge_rate_kw: float,
    soc_per_kwh: float,
    standard: EVChargeSchedule,
    carbon_weight: float = 0,
    force_current: bool = False,
) -> tuple[EVChargeSchedule, EVDecisionEvidence]:
    """Find a valid schedule, retaining an independently constructed fallback."""
    interval = timedelta(minutes=int(options.get("planning_interval_minutes", 5)))
    current_soc = float(context.current_ev_soc_percent or 0)
    selected_strategy = strategy(options)
    continuous = selected_strategy == "continuous"
    buffer = timedelta(minutes=max(float(options.get("ev_readiness_buffer_minutes", 30)), 0))
    buffered_deadline = ready_by - buffer
    limit_enabled = bool(options.get("ev_price_limit_enabled", False))
    normal_limit = float(options.get("ev_max_import_price", 1)) if limit_enabled else float("inf")
    emergency_limit = finite(options.get("ev_emergency_price")) or 0.0
    session_used = max(float(context.ev_evidence.get("emergency_spend", 0)), 0)
    budget = max(float(options.get("ev_emergency_budget", 0)) - session_used, 0)
    if context.ev_evidence.get("budget_uncertain"):
        budget = 0.0
    emergency = bool(
        limit_enabled
        and options.get("ev_price_policy") == "departure_priority"
        and emergency_limit > normal_limit
        and budget > 0
    )
    capability = context.ev_evidence.get("power_capability")
    power_mapping_invalid = bool(context.ev_evidence.get("power_limit_mapped") and capability is None)
    grid_limit = float(options.get("grid_import_limit_kw", 0))
    slots: list[ChargeSlot] = []
    excluded_capacity = 0
    forecast_missing = False
    covered_until = context.created_at
    unknown_carbon = max((finite(s.carbon_intensity_g_per_kwh) or 0 for s in context.slots), default=0)
    export_limits = {
        slot.valid_at: watts / 1000
        for slot in context.slots
        if (watts := assumed_export_limit_watts(context, slot.valid_at)) is not None
    } if context.export_limit else {}
    for index, source in enumerate(context.slots):
        start = max(source.valid_at, context.created_at)
        end = min(interval_end(source, interval.total_seconds() / 60), ready_by)
        if end <= start:
            continue
        if start > covered_until + timedelta(seconds=1):
            forecast_missing = True
        covered_until = max(covered_until, end)
        values = [
            finite(v)
            for v in (
                source.import_price,
                source.pv_forecast_lower_kw if source.pv_forecast_lower_kw is not None else source.pv_forecast_kw,
                source.baseline_load_forecast_upper_kw
                if source.baseline_load_forecast_upper_kw is not None
                else source.baseline_load_forecast_kw,
            )
        ]
        if any(v is None for v in values):
            forecast_missing = True
            continue
        price, pv, load = values
        assert price is not None and pv is not None and load is not None
        headroom = max(grid_limit - load - max(source.projected_hvac_load_kw, 0) + pv, 0)
        power = capability.power(min(headroom, charge_rate_kw)) if capability else charge_rate_kw
        if power_mapping_invalid or power <= 0 or power > headroom + 1e-6:
            excluded_capacity += 1
            continue
        current = index == 0
        daylight_selected = any(
            a.valid_at == source.valid_at and a.allocation_source == "daylight" for a in standard.allocations
        )
        if (
            start < earliest_start
            and not daylight_selected
            and not (current and (force_current or continuous and context.ev_charging is True))
        ):
            continue
        daylight = any(w.start <= start and end <= w.end for w in context.daylight_windows)
        if price <= normal_limit or emergency and price <= emergency_limit:
            intensity = finite(source.carbon_intensity_g_per_kwh)
            slots.append(ChargeSlot(
                index, start, end, power, price, price <= normal_limit, daylight,
                (end - start).total_seconds() / 3600,
                max(intensity if intensity is not None else unknown_carbon, 0),
                ChargeEconomics.from_slot(source, export_limits.get(source.valid_at)),
            ))
    forecast_missing |= covered_until < ready_by
    by_index = {slot.index: slot for slot in slots}
    compare_start = (
        context.ev_charging is False and current_soc < target and not force_current
        and 0 in by_index and by_index[0].start == context.created_at
        and not context.ev_evidence.get("load_fallback", {}).get("fallback_applied")
        and not context.ev_evidence.get("vehicle_suspended")
        and not any(override.kind == "manual_ev_charging" for override in context.active_overrides)
    )
    battery_simulate = _battery_simulator(context, options, interval, export_limits=export_limits)
    baseline, terminal_value, battery_reason = battery_simulate({})
    scenarios: list[tuple[Callable[[Mapping[int, float]], tuple[float, float, str]], float]] = []
    battery_present = context.current_battery_soc_percent is not None or bool(context.current_enphase_profile)
    if battery_reason == "battery_profile_or_model_unavailable" and context.current_enphase_profile:
        for mode in ("self_consumption", "backup"):
            scenario_simulate = _battery_simulator(context, options, interval, mode, export_limits=export_limits)
            scenario_baseline, scenario_terminal, reason = scenario_simulate({})
            if reason == "observed_profile_simulation":
                scenarios.append((scenario_simulate, scenario_baseline))
                terminal_value = scenario_terminal
        if scenarios:
            battery_reason = "uncertain_profile_conservative_scenarios"
    grid_sensitivity = battery_present and not scenarios and battery_reason != "observed_profile_simulation"

    evaluations = 0
    results: list[Simulation] = []
    cached: dict[tuple[tuple[int, float], ...], Simulation | None] = {}
    configured_actions = int(options.get("max_daily_ev_actions", 10))
    action_limit = (
        max(int(context.ev_evidence.get("remaining_actions", configured_actions)), 0)
        if configured_actions > 0
        else 10000
    )

    action_limited_feasible = False

    daylight_enabled = bool(options.get("ev_daylight_lowest_cost_charging_enabled"))
    daylight_available = daylight_enabled and any(slot.daylight for slot in slots)
    # Telemetry can carry an empty or immature model. Only a rate difference
    # can make the two projections diverge; both apply the same delivery fraction.
    charge_curve = _charge_curve(context, soc_per_kwh)
    curve = charge_curve.bands
    projections_differ = any(band.expected_rate != band.conservative_rate for band in curve)
    seed_rate = min(soc_per_kwh, curve[bisect_right(_SOC_BAND_STARTS, current_soc, lo=1) - 1].conservative_rate)
    continuity_tolerance = timedelta(seconds=1)
    delivery_paused = context.ev_charging is True and context.ev_evidence.get("delivery_status") in {
        "stalled", "unavailable",
    }

    def project_delivery(soc: float, item: ChargeSlot, power: float) -> tuple[float, float, float, float]:
        """Project conservative delivery for candidate ranking and final allocations."""
        if item.index == 0 and delivery_paused:
            power = 0.0
        after, energy, hours = _charge_interval(curve, soc, target, power, item.hours)
        return power, after, energy, hours

    def simulate(signature: tuple[tuple[int, float], ...]) -> Simulation | None:
        nonlocal action_limited_feasible
        # Retained schedules and refinement must obey the same current-slot
        # constraints as seed generation. Safety/price exclusions remain final.
        if (signature and 0 in by_index and signature[0][0] != 0
                and (force_current or continuous and context.ev_charging is True)):
            return None
        soc, expected_soc = current_soc, current_soc
        powers: dict[int, float] = {}
        energies: dict[int, float] = {}
        cost = grid_cost = carbon = extra = daylight_energy = 0.0
        completion = expected_completion = context.created_at if soc >= target else None
        transitions = 0
        previous_active = context.ev_charging is True
        previous_power = capability.current * capability.kw_per_unit if capability and previous_active else None
        previous_end = context.created_at
        started = False
        dwell_violations = 0
        run_start = context.created_at
        for index, power in signature:
            item = by_index.get(index)
            if item is None or power > item.power_kw + 1e-6:
                return None
            if soc >= target - 1e-7:
                break
            if capability:
                legal = capability.power(power)
                if legal <= 0 or abs(legal - power) > 1e-6:
                    return None
            elif abs(power - charge_rate_kw) > 1e-6:
                return None
            contiguous = item.start <= previous_end + continuity_tolerance
            if continuous and started and not contiguous:
                return None
            if previous_active and not contiguous:
                if selected_strategy == "adaptive" and all(
                    i in by_index for i in range(max(powers, default=-1) + 1, index)
                ):
                    dwell = timedelta(minutes=float(options.get("ev_min_dwell_minutes", 15)))
                    dwell_violations += int(previous_end - run_start < dwell)
                    dwell_violations += int(item.start - previous_end < dwell)
                transitions += 1
                previous_active = False
            if not previous_active:
                run_start = item.start
                transitions += 1
            elif capability and previous_power is not None and abs(previous_power - power) > 1e-6:
                transitions += 1
            previous_power = power
            previous_active = True
            started = True
            prediction_power, after, energy, duration_hours = project_delivery(soc, item, power)
            physical_end = item.start + timedelta(hours=duration_hours) if after >= target - 1e-6 else item.end
            if projections_differ:
                expected_after, expected_energy, expected_hours = _charge_interval(
                    curve, expected_soc, target, prediction_power, item.hours, expected=True,
                )
            else:
                expected_after, expected_energy, expected_hours = after, energy, duration_hours
            if expected_completion is None and expected_after >= target - 1e-6:
                expected_completion = item.start + timedelta(hours=expected_hours)
            # Missing delivery evidence cannot credit readiness, but a live
            # charge command can still draw its full limit throughout the slot.
            # Price, carbon, battery and emergency budgets must include that exposure.
            if prediction_power == 0:
                expected_energy, expected_hours = power * item.hours, item.hours
            if not item.normal_price:
                exposure_energy = expected_energy if prediction_power == 0 else energy
                exposure_hours = expected_hours if prediction_power == 0 else duration_hours
                _, _, exposure_grid = item.economics.components(
                    exposure_energy / exposure_hours if exposure_hours else 0,
                )
                increment = exposure_grid * exposure_hours * (item.import_price - normal_limit)
                if extra + increment > budget + 1e-8:
                    return None
                extra += increment
            expected_effective, _, expected_grid = item.economics.components(
                expected_energy / expected_hours if expected_hours else 0,
            )
            cost += expected_energy * (expected_effective if expected_effective is not None else item.import_price)
            if grid_sensitivity:
                grid_cost += expected_energy * item.import_price
            carbon += expected_grid * expected_hours * item.carbon_intensity
            if item.daylight:
                daylight_energy += energy
            powers[index] = power
            energies[index] = expected_energy
            soc, expected_soc, previous_end = after, expected_after, physical_end
            if soc >= target - 1e-6:
                completion = physical_end
        if previous_active:
            transitions += 1  # Reserve the eventual stop, including an empty stop schedule.
        if transitions > action_limit and powers:
            action_limited_feasible |= soc >= target - 1e-6
            return None
        if battery_reason == "observed_profile_simulation":
            total, _, _ = battery_simulate(energies)
            cost = total - baseline
            scenario_costs: tuple[float, ...] = (cost,)
        elif scenarios:
            scenario_costs = (
                cost, *(simulate_battery(energies)[0] - before for simulate_battery, before in scenarios),
            )
            cost = max(scenario_costs)
        else:
            scenario_costs = (cost, grid_cost) if grid_sensitivity else (cost,)

        schedule = EVChargeSchedule(
            [], target, soc, max(target - current_soc, 0), soc < target - 1e-6, "bounded_ev_schedule"
        )
        return Simulation(
            schedule,
            powers,
            cost,
            scenario_costs,
            carbon,
            extra,
            completion,
            expected_completion,
            transitions,
            terminal_value,
            battery_reason,
            daylight_energy,
            dwell_violations,
        )

    def add(requested: Mapping[int, float]) -> Simulation | None:
        nonlocal evaluations
        signature = tuple(sorted((i, round(p, 6)) for i, p in requested.items() if p > 0))
        if signature in cached:
            return cached[signature]
        if evaluations >= MAX_EVALUATIONS:
            return None
        evaluations += 1
        result = simulate(signature)
        cached[signature] = result
        if result is not None:
            results.append(result)
        return result

    def fill(ordered: list[ChargeSlot]) -> dict[int, float]:
        remaining = max(target - current_soc, 0)
        chosen: dict[int, float] = {}
        # Conservative aggregate estimate only seeds the candidate. The simulator
        # checks band transitions and additional chronological slots are explored.
        for item in ordered:
            chosen[item.index] = item.power_kw
            remaining -= item.power_kw * item.hours * seed_rate
            if remaining <= 0:
                break
        return chosen

    def generate(eligible: list[ChargeSlot]) -> None:
        if continuous:
            for offset, first in enumerate(eligible):
                if evaluations >= MAX_EVALUATIONS:
                    break
                if (
                    force_current or context.ev_charging is True and any(s.index == 0 for s in eligible)
                ) and first.index != 0:
                    continue
                run = [first]
                for item in eligible[offset + 1 :]:
                    if item.start > run[-1].end + timedelta(seconds=1):
                        break
                    run.append(item)
                add({item.index: item.power_kw for item in run})
        else:
            # Earliest feasible is evaluated before economic alternatives.
            add({item.index: item.power_kw for item in eligible})
            add(fill(list(reversed(eligible))))
            ranked = sorted(
                eligible, key=lambda s: (s.economics.components(s.power_kw)[0], s.start)
            )
            add(fill(ranked))
            daylight_ranked = sorted(ranked, key=lambda s: not s.daylight)
            if options.get("ev_daylight_lowest_cost_charging_enabled"):
                add(fill(daylight_ranked))
            add(fill([s for s in eligible if s.end <= buffered_deadline]))
        if capability:
            solar_following = {}
            for item in eligible:
                source = context.slots[item.index]
                surplus = max(
                    float(source.pv_forecast_kw or 0)
                    - float(source.baseline_load_forecast_kw or 0)
                    - source.projected_hvac_load_kw,
                    0,
                )
                power = capability.power(min(item.power_kw, surplus))
                if power > 0:
                    solar_following[item.index] = power
            add(solar_following)

    def contiguous_seeds(eligible: list[ChargeSlot], *, buffered_wait: bool = False) -> None:
        for offset, first in enumerate(eligible):
            if evaluations >= MAX_EVALUATIONS:
                return
            run = [first]
            for item in eligible[offset + 1:]:
                if item.start > run[-1].end + timedelta(seconds=1):
                    break
                run.append(item)
            candidate = add({item.index: item.power_kw for item in run})
            if (buffered_wait and candidate and candidate.completion and candidate.completion <= buffered_deadline
                    and candidate.dwell_violations == 0):
                return

    add({})
    normal = [s for s in slots if s.normal_price]
    generate(normal)
    if compare_start and not continuous and normal and normal[0].index == 0:
        later = normal[1:]
        generate(later)
        cheapest_later = sorted(later, key=lambda s: (s.economics.components(s.power_kw)[0], s.start))
        add(fill([normal[0], *cheapest_later]))
        # A later contiguous window can protect the buffer and dwell when
        # fragmented seeds cannot.
        if not any(0 not in r.powers and r.completion and r.completion <= buffered_deadline
                   and r.dwell_violations == 0 for r in results):
            contiguous_seeds(later, buffered_wait=True)
    if not continuous and not any(not r.schedule.infeasible for r in results):
        contiguous_seeds(normal)
    normal_feasible = any(not r.schedule.infeasible for r in results)
    normal_capacity_soc = current_soc
    for item in normal:
        normal_capacity_soc, _, _ = _charge_interval(
            curve, normal_capacity_soc, 100, item.power_kw, item.hours,
        )
    normal_shortfall_proven = normal_capacity_soc < target - 1e-6 or continuous and capability is None
    if not normal_feasible and emergency and normal_shortfall_proven:
        generate(slots)
    else:
        # A bounded search failure is not authority to exceed the user's ceiling.
        by_index = {s.index: s for s in normal}
    old = context.ev_evidence.get("retained_schedule", [])
    retained = {}
    for item in old if isinstance(old, list) else []:
        for candidate in slots:
            if item.get("valid_at") == context.slots[candidate.index].valid_at.isoformat():
                power = finite(item.get("physical_power_kw")) or charge_rate_kw
                retained[candidate.index] = power
    retained_result = add(retained) if retained else None
    if retained_result is None and selected_strategy == "adaptive" and context.ev_charging is True:
        retained_result = next((r for r in results if 0 in r.powers), None)
    # Revalidate the existing allocator output; it has no authority to bypass capacity.
    add(
        {
            s.index: s.power_kw
            for s in slots
            if any(a.valid_at == context.slots[s.index].valid_at for a in standard.allocations)
        }
    )

    def rank(result: Simulation) -> tuple[Any, ...]:
        return (
            result.schedule.infeasible,
            -result.schedule.scheduled_soc_percent if result.schedule.infeasible else 0,
            result.completion is None or result.completion > buffered_deadline,
            result.dwell_violations,
            result.cost,
            -result.daylight_energy if options.get("ev_daylight_lowest_cost_charging_enabled") else 0,
            result.completion or ready_by,
        )

    def refine(seed: Simulation, eligible: list[ChargeSlot], limit: int) -> None:
        for _ in range(4):
            before = seed
            for source_index in sorted(seed.powers):
                for destination in eligible:
                    if evaluations >= limit:
                        return
                    if destination.index in seed.powers:
                        continue
                    if source_index not in seed.powers:
                        break
                    moved = dict(seed.powers)
                    moved.pop(source_index)
                    moved[destination.index] = destination.power_kw
                    refined = add(moved)
                    if refined is not None and rank(refined) < rank(seed):
                        seed = refined
                if capability:
                    power = seed.powers.get(source_index, 0) - capability.step * capability.kw_per_unit
                    moved = dict(seed.powers)
                    moved[source_index] = capability.power(power)
                    refined = add(moved)
                    if refined is not None and rank(refined) < rank(seed):
                        seed = refined
            indices = sorted(seed.powers)
            if len(indices) > 1:
                for destination in eligible:
                    if evaluations >= limit:
                        return
                    shifted = {destination.index + i - indices[0]: power for i, power in seed.powers.items()}
                    if any(i not in by_index for i in shifted):
                        continue
                    refined = add(shifted)
                    if refined is not None and rank(refined) < rank(seed):
                        seed = refined
            if seed is before or evaluations >= limit:
                break

    if selected_strategy in {"split", "adaptive"}:
        if compare_start:
            wait_seed = min((r for r in results if r.powers and 0 not in r.powers), key=rank, default=None)
            if wait_seed is not None:
                refine(wait_seed, [s for s in slots if s.index != 0], MAX_EVALUATIONS // 4)
        refine(min(results, key=rank), slots, MAX_EVALUATIONS)
    best = min(results, key=rank)
    # Carbon uses the existing normalized cost/emission preference within the
    # same feasibility, buffer, and dwell class. Daylight is a tie-breaker,
    # never authority to displace a cheaper economic choice.
    if carbon_weight > 0:
        best_class = rank(best)[:4]
        peers = [r for r in results if rank(r)[:4] == best_class]
        costs, emissions = [r.cost for r in peers], [r.carbon for r in peers]
        cost_min, emissions_min = min(costs), min(emissions)
        cost_range = max(max(costs) - cost_min, 1e-9)
        emissions_range = max(max(emissions) - emissions_min, 1e-9)
        weight = min(max(carbon_weight, 0), 1)
        best = min(
            peers,
            key=lambda r: (
                (1 - weight) * (r.cost - cost_min) / cost_range
                + weight * (r.carbon - emissions_min) / emissions_range,
                r.cost,
                -r.daylight_energy if options.get("ev_daylight_lowest_cost_charging_enabled") else 0,
            ),
        )
    retained_reason = "candidate_selected"
    proposed_saving = retained_result.cost - best.cost if retained_result else None
    if retained_result is not None and rank(retained_result)[:4] <= rank(best)[:4]:
        saving = retained_result.cost - best.cost
        threshold = max(
            float(options.get("ev_schedule_min_saving", 0.5)),
            abs(retained_result.cost) * float(options.get("ev_schedule_min_saving_percent", 5)) / 100,
        )
        if saving < threshold:
            best = retained_result
            retained_reason = "saving_below_schedule_change_threshold"
    last_transition = timestamp(context.ev_evidence.get("last_transition_at"))
    if selected_strategy == "adaptive" and last_transition is not None:
        dwell_until = last_transition + timedelta(minutes=float(options.get("ev_min_dwell_minutes", 15)))
        if context.created_at < dwell_until and (0 in best.powers) != (context.ev_charging is True):
            stable = [
                r for r in results if (0 in r.powers) == (context.ev_charging is True) and rank(r)[:3] <= rank(best)[:3]
            ]
            if stable:
                best = min(stable, key=rank)
                retained_reason = "minimum_dwell_active"
    start_comparison: StartComparison | None = None
    if compare_start:
        now_candidate = min((r for r in results if 0 in r.powers), key=rank, default=None)
        wait_candidate = min((r for r in results if r.powers and 0 not in r.powers), key=rank, default=None)
        savings = _paired_start_savings(now_candidate, wait_candidate)
        wait_buffered = bool(wait_candidate and not wait_candidate.schedule.infeasible
                             and wait_candidate.completion and wait_candidate.completion <= buffered_deadline)
        start_policy_tie = bool(
            now_candidate and wait_candidate and savings and min(savings) == max(savings) == 0
            and ((carbon_weight > 0 and now_candidate.carbon < wait_candidate.carbon)
                 or (daylight_enabled and now_candidate.daylight_energy > wait_candidate.daylight_energy))
        )
        if (0 in best.powers and now_candidate is not None and wait_candidate is not None
                and wait_buffered and rank(wait_candidate)[:4] <= rank(best)[:4] and savings):
            if min(savings) <= 0 and not start_policy_tie:
                best = wait_candidate
                retained_reason = "deferred_idle_start"
            elif best is not now_candidate and min(_paired_start_savings(best, wait_candidate), default=0) <= 0:
                # Authorize the economical start using the schedule that
                # demonstrated it, even if a prior schedule also started now.
                best = now_candidate
                retained_reason = "idle_start_candidate_validated"
        if 0 in best.powers:
            if wait_candidate is None or wait_candidate.schedule.infeasible:
                start_reason = "ev_wait_schedule_unvalidated"
            elif not wait_buffered:
                start_reason = "ev_wait_misses_readiness_buffer"
            elif wait_candidate.dwell_violations > best.dwell_violations:
                start_reason = "ev_start_respects_dwell"
            elif start_policy_tie:
                start_reason = "ev_start_preferred_by_policy"
            else:
                start_reason = "ev_start_clear_saving"
        elif retained_reason not in {"candidate_selected", "deferred_idle_start"}:
            start_reason = retained_reason
        elif not savings or (now_candidate is not None and rank(best)[:4] < rank(now_candidate)[:4]):
            start_reason = "ev_wait_preferred_by_constraints"
        elif max(savings) < 0:
            start_reason = "ev_wait_lower_cost"
        elif min(savings) <= 0 < max(savings):
            start_reason = "ev_wait_saving_uncertain"
        elif min(savings) > 0:
            start_reason = "ev_wait_preferred_by_policy"
        else:
            start_reason = "ev_wait_no_clear_start_saving"
        start_comparison = {
            "decision": "start_now" if 0 in best.powers else "wait",
            "reason": start_reason,
            "start_now": _start_candidate(now_candidate, by_index),
            "wait": _start_candidate(wait_candidate, by_index),
            "start_now_saving_min": min(savings, default=None),
            "start_now_saving_max": max(savings, default=None),
        }
    capacity_soc = current_soc
    for item in slots:
        capacity_soc, _, _ = _charge_interval(
            curve, capacity_soc, 100, item.power_kw, item.hours,
        )
    status = "valid_schedule"
    if best.schedule.infeasible:
        status = (
            "ev_daily_action_cap_reached"
            if action_limited_feasible
            else "forecast_coverage_insufficient"
            if forecast_missing
            else "capacity_or_price_shortfall"
            if capacity_soc < target - 1e-6
            else "search_no_feasible_schedule"
        )
    latest = max(
        (context.slots[next(iter(r.powers))].valid_at for r in results if not r.schedule.infeasible and r.powers),
        default=None,
    )
    # Materialize presentation data only for the selected physical powers.
    soc = current_soc
    for index, power in best.powers.items():
        item = by_index[index]
        _, after, energy, duration = project_delivery(soc, item, power)
        source = context.slots[index]
        effective, solar, grid = item.economics.components(energy / duration if duration else 0)
        best.schedule.allocations.append(EVChargeAllocation(
            source.valid_at, energy / item.hours, after - soc, item.import_price, effective, solar, grid,
            source.carbon_intensity_g_per_kwh,
            grid * duration * source.carbon_intensity_g_per_kwh
            if source.carbon_intensity_g_per_kwh is not None else None,
            "daylight" if item.daylight and daylight_enabled
            else "ready_by_fallback" if daylight_available else "ready_by",
        ))
        soc = after
    physical = {context.slots[i].valid_at.isoformat(): p for i, p in best.powers.items()}
    best.schedule.reason = (
        "already_at_target"
        if current_soc >= target
        else "continuous_charging_window_before_ready_by"
        if continuous and not best.schedule.infeasible
        else status
    )
    evidence: EVDecisionEvidence = {
        "strategy": selected_strategy,
        "search_status": status,
        "candidate_evaluations": evaluations,
        "search_limit": MAX_EVALUATIONS,
        "action_limit": configured_actions,
        "remaining_actions": action_limit,
        "capacity_excluded_slots": excluded_capacity,
        "forecast_complete_to_ready_by": not forecast_missing,
        "expected_completion": best.expected_completion.isoformat() if best.expected_completion else None,
        "conservative_completion": best.completion.isoformat() if best.completion else None,
        "latest_validated_start": latest.isoformat() if latest else None,
        "readiness_margin_minutes": (ready_by - best.completion).total_seconds() / 60 if best.completion else None,
        "readiness_buffer_minutes": buffer.total_seconds() / 60,
        "projected_departure_soc": round(best.schedule.scheduled_soc_percent, 3),
        "maximum_recoverable_soc": round(capacity_soc, 3),
        "delivery_status": context.ev_evidence.get("delivery_status", "configured_estimate"),
        "charging_model_source": "measured" if charge_curve.measured else "configured_or_recorder_calibration",
        "charging_model_observed_minutes": charge_curve.observed_minutes,
        "modelled_incremental_cost": round(best.cost, 4),
        "estimated_grid_carbon_g": round(best.carbon, 3),
        "battery_cost_reason": battery_reason,
        "terminal_energy_value": terminal_value,
        "emergency_policy": options.get("ev_price_policy", "hard_ceiling"),
        "emergency_spend_used": session_used,
        "emergency_budget_remaining": budget,
        "planned_emergency_extra": round(best.extra, 6),
        "schedule_change_reason": retained_reason,
        "retained_schedule_saving": round(proposed_saving, 4) if proposed_saving is not None else None,
        "planned_transitions": best.transitions,
        "readiness_dwell_exceptions": best.dwell_violations,
        "physical_power_by_time": physical,
        "allocation_intervals": {
            allocation.valid_at.isoformat(): {
                "interval_start": by_index[index].start.isoformat(),
                "interval_end": min(by_index[index].end, best.completion or ready_by).isoformat(),
                "energy_kwh": allocation.charge_kw * by_index[index].hours,
            }
            for index, allocation in zip(best.powers, best.schedule.allocations, strict=True)
        },
    }
    if start_comparison is not None:
        evidence["start_comparison"] = start_comparison
    return best.schedule, evidence
