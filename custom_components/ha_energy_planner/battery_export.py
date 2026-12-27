"""Compare time-limited, full-power discharge with the same home's self-consumption.

Authority and schedule ownership are independently rechecked by the executor.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import isfinite, sqrt
from typing import Any, NamedTuple

from .battery_policy import MIN_GAIN as MIN_GAIN
from .const import (
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_WEAR_COST,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_PLANNING_HORIZON_HOURS,
    CONF_PLANNING_INTERVAL_MINUTES,
)
from .ev_runtime import allocated_deliveries
from .export_limit_policy import battery_export_intervals
from .models import (
    ActionAsset,
    BatteryExportAdvice,
    BatteryExportWindow,
    DecisionContext,
    DecisionSlot,
    InputHealth,
    PlanAction,
)
from .planner_battery import _battery_model, self_consumption_step
from .planning_grid import slot_end

BLOCKER = (
    "Weekly schedules require verified ownership, operation and cleanup. "
    "Estimates use the configured SOC floor. Device reserve is unverified."
)


@dataclass(frozen=True, slots=True)
class Period:
    start: datetime
    hours: float
    net: float  # AC demand minus PV, kW
    buy: float
    sell: float
    cap: float
    verified: bool
    available: bool
    inflexible_net_kw: float
    expected_net_kw: float
    low_net_kw: float = 0.0
    wait: bool = False
    observed_charge_kw: float = 0.
    observed_discharge_kw: float = 0.


class Flow(NamedTuple):
    stored: float
    imports: float  # signed cost
    credit_risk: float
    revenue: float
    possible_pv_credit: float
    wear: float
    unsupported_hours: float

    @property
    def cost(self) -> float:
        return self.imports + self.credit_risk + self.wear - self.revenue

    def adjusted_cost(self, risk: float, baseline: Flow) -> float:
        """Include sale uncertainty and displaced potential solar credits."""
        displaced = baseline.possible_pv_credit - self.possible_pv_credit
        return self.cost + risk + displaced


@dataclass(slots=True)
class Balance:
    stored: float
    cost: float


class ExportRun(NamedTuple):
    period_index: int
    minutes: float


@dataclass(slots=True)
class Path:
    conservative: Balance
    central: Balance
    windows: tuple[ExportRun, ...]
    lower_gain: float


def _delivery_slots(
    slots: list[DecisionSlot], actions: list[PlanAction], interval: int,
) -> Iterator[DecisionSlot]:
    """Split local allocations at actual starts, power changes and target completion.

    Keep peak reservations in the original plan. Only the detached comparison
    uses delivered kWh divided by the time actually allocated to charging.
    """
    # AI projection has already split retained windows at ownership ends
    # and renewal starts. No retained prefix shares a new allocation.
    deliveries: list[tuple[datetime, datetime, float]] = []
    for action in actions:
        if action.asset != ActionAsset.EV:
            continue
        deliveries.extend(allocated_deliveries(action.desired_state, slots[0].valid_at if slots else None))
    ordered = iter(sorted(deliveries))
    draw = next(ordered, None)
    for slot in slots:
        stop = slot_end(slot, interval)
        if draw is None or draw[0] >= stop:
            until = slot.expected_ev_until
            if until is not None and slot.valid_at < until < stop:
                yield replace(slot, end_at=until)
                yield replace(slot, valid_at=until, expected_ev_kw=0)
                continue
            yield slot
            continue
        at = slot.valid_at
        while draw is not None and draw[0] < stop:
            begins, ends, energy = draw
            if begins > at:
                yield replace(slot, valid_at=at, end_at=begins, projected_ev_load_kw=0, expected_ev_kw=0)
            if ends > begins:
                power = energy * 3600 / (ends - begins).total_seconds()
                yield replace(slot, valid_at=begins, end_at=ends, projected_ev_load_kw=power, expected_ev_kw=power)
            at = ends
            draw = next(ordered, None)
        if at < stop:
            yield replace(slot, valid_at=at, end_at=stop, projected_ev_load_kw=0, expected_ev_kw=0)


def _periods(
    context: DecisionContext, options: Mapping[str, Any], actions: list[PlanAction],
) -> list[Period]:
    periods: list[Period] = []
    start = context.created_at
    for slot in _delivery_slots(context.slots, actions, options[CONF_PLANNING_INTERVAL_MINUTES]):
        end = slot_end(slot, options[CONF_PLANNING_INTERVAL_MINUTES])
        pv = slot.pv_forecast_lower_kw if slot.pv_forecast_lower_kw is not None else slot.pv_forecast_kw
        load = (slot.baseline_load_forecast_upper_kw if slot.baseline_load_forecast_upper_kw is not None
                else slot.baseline_load_forecast_kw)
        buy, sell = slot.import_price, slot.export_price
        other = context.battery_export_evidence.get("other_ev_kw", 0)
        if (slot.valid_at != start or end <= start or pv is None or load is None or buy is None or sell is None
                or not isfinite(buy) or not isfinite(sell)
                or any(not isfinite(x) or x < 0 for x in
                       (pv, load, slot.projected_ev_load_kw, slot.projected_hvac_load_kw, other,
                        slot.expected_ev_load_kw, slot.expected_hvac_load_kw, slot.upper_hvac_kw))):
            return periods if slot.valid_at >= start else []
        if (slot.pv_forecast_kw is None or slot.baseline_load_forecast_kw is None
                or not pv <= slot.pv_forecast_kw < float("inf") or not 0 <= slot.baseline_load_forecast_kw <= load):
            return periods
        # Another entry's reservation protects headroom but does not prove a
        # future charging schedule. Check the sale without it as well.
        # The higher-power climate trajectory can reach its target sooner.
        # Bound each period independently, without clipping central demand.
        ev = max(slot.projected_ev_load_kw, slot.expected_ev_load_kw)
        hvac = max(slot.projected_hvac_load_kw, slot.expected_hvac_load_kw, slot.upper_hvac_kw)
        if context.climate_inputs.get("load_excludes_hvac") and context.current_hvac_mode not in (None, "off"):
            hvac = max(hvac, context.current_hvac_power_kw or 0.0)
        net = load + ev + hvac + other - pv
        flexible = slot.expected_ev_load_kw + slot.expected_hvac_load_kw
        # A charging or HVAC window can end early. Never depend on it to
        # keep the inverter within the site limit.
        inflexible_net_kw = slot.baseline_load_forecast_kw - slot.pv_forecast_kw
        for at, stop, limit_kw, verified in battery_export_intervals(context, start, end):
            duration = (stop - at).total_seconds() / 3600
            caps = (options[CONF_GRID_EXPORT_LIMIT_KW], slot.confirmed_export_cap_kw, limit_kw,
                    context.battery_export_evidence.get("gateway_cap_kw"))
            cap = min(x for x in caps if isinstance(x, int | float))
            profile = slot.planned_battery_profile or context.current_enphase_profile
            available = bool(profile and profile == context.enphase_self_consumption_profile)
            periods.append(Period(at, duration, net, buy, sell, cap, verified, available, inflexible_net_kw,
                                  inflexible_net_kw + flexible,
                                  max(0, 2 * slot.baseline_load_forecast_kw - load) + flexible
                                  - (2 * slot.pv_forecast_kw - pv)))
        start = end
    return periods


@dataclass(slots=True)
class Model:
    battery: dict[str, float]
    efficiency: float
    floor: float
    power: float
    wear: float
    terminal: float
    confidence: float
    import_limit: float

    def charge_kw(self, p: Period) -> float:
        return p.observed_charge_kw or self.battery["max_charge_kw"]

    def discharge_kw(self, p: Period) -> float:
        return p.observed_discharge_kw or self.power

    def net_export_kw(self, p: Period) -> float:
        """Net site export during a scheduled discharge, including concurrent PV."""
        return self.discharge_kw(p) - p.net

    def flow(self, p: Period, stored: float, minutes: float) -> Flow:
        """Discharge first, then resume ordinary solar charging or self-consumption."""
        run = minutes / 60
        remaining = p.hours - run
        delivered = self.discharge_kw(p) * run
        stored -= delivered / self.efficiency
        demand = p.net * remaining
        after, grid = self_consumption_step(self.battery, stored, demand, remaining, discharge=True)
        # A full battery can start spilling PV partway through this interval.
        # Apply the cap to instantaneous surplus on each side of that boundary.
        solar = max(-p.net, 0)
        charge = min(solar, self.battery["max_charge_kw"])
        charging = (grid - demand) / charge if charge else 0.0
        exported = (self.net_export_kw(p) * run + min(solar - charge, p.cap) * charging
                    + min(solar, p.cap) * (remaining - charging))
        throughput = delivered + max(demand - grid, 0)
        # Once the floor is reached the full net load falls on the grid.
        unsupported = max(grid - max(p.net - self.power, 0) * remaining, 0) / max(min(p.net, self.power), 1e-9)
        imports = max(grid, 0) * p.buy
        credit_risk = max(-imports, 0) * (1 - self.confidence)
        # Outside verified coverage never book a sale or assume PV curtailment
        # makes recharging free. Only displaced positive credits count as a cost.
        revenue = exported * p.sell if p.verified else 0.0
        possible_pv_credit = 0.0 if p.verified else exported * max(p.sell, 0)
        return Flow(after, imports, credit_risk, revenue, possible_pv_credit, throughput * self.wear, unsupported)

    def battery_to_grid_kwh(self, p: Period, minutes: float) -> float:
        """Exclude simultaneous PV export and discharge serving the home."""
        return min(self.discharge_kw(p), max(self.net_export_kw(p), 0)) * minutes / 60

    def risk(self, p: Period, minutes: float) -> float:
        return (1 - self.confidence) * self.battery_to_grid_kwh(p, minutes) * p.sell

    def available_minutes(self, p: Period, stored: float) -> float:
        """Never depend on a net export cap throttling the inverter."""
        net_export = self.net_export_kw(p)
        if (p.wait or not p.verified or p.sell < 0 or not 0 < net_export <= self.power - p.net <= p.cap
                or not 0 < self.power - p.inflexible_net_kw <= p.cap):
            return 0
        power = self.discharge_kw(p)
        return max(0, 60 * min(p.hours, (stored - self.floor) * self.efficiency / power))

    def choices(self, p: Period, stored: float) -> set[float]:
        return set(range(int(self.available_minutes(p, stored) + 1e-9) + 1))

    def import_conflict(self, p: Period, baseline: Flow, candidate: Flow) -> bool:
        return p.net > self.import_limit and candidate.unsupported_hours > baseline.unsupported_hours + 1e-8

    def benefit(self, normal: Balance, sale: Balance) -> float:
        """Credit the difference in useful energy remaining after both schedules."""
        return normal.cost - sale.cost - (normal.stored - sale.stored) * self.terminal

    def advance(
        self, p: Period, prior: Balance, minutes: float, baseline: Flow | None = None,
    ) -> tuple[Balance, Flow]:
        flow = self.flow(p, prior.stored, minutes)
        cost = flow.adjusted_cost(self.risk(p, minutes), baseline or flow)
        return Balance(flow.stored, prior.cost + cost), flow

    def optimise(
        self, periods: list[Period], expected: list[Period], initial: float, remaining: float = 0,
    ) -> tuple[Path, Path]:
        """Rank each schedule by its lower benefit across both forecasts.

        Retain the exact no-sale path plus a bounded frontier at one-minute discharge
        resolution where possible. The central net demand is never above the upper bound,
        so the conservative SOC sets the maximum feasible duration.
        """
        normal = Path(Balance(initial, 0), Balance(initial, 0), (), 0)
        # At 4 kW a minute moves only 0.067 kWh. A fixed 1% SOC bucket
        # could discard full five-minute runs before later replenishment.
        capacity = self.battery["capacity_kwh"]
        buckets = min(200, max(100, 60 * capacity * self.efficiency / self.power + 1))
        # Only share balances when both trajectories match for the entire horizon.
        shared = periods is expected
        frontier = [normal]
        for i, (p, central) in enumerate(zip(periods, expected, strict=True)):
            candidates: dict[int, Path] = {}
            base, base_flow = self.advance(p, normal.conservative, 0)
            reference, reference_flow = (base, base_flow) if shared else self.advance(central, normal.central, 0)
            normal = Path(base, reference, (), 0)
            for path in frontier:
                choices = self.choices(p, path.conservative.stored)
                # Reprice the exact remainder of a device-owned trade, even
                # when less than a whole minute is left. Never extend it.
                if i == 0 and 0 < remaining <= self.available_minutes(p, initial) + 1e-9:
                    choices.add(remaining)
                for minutes in choices:
                    sale, flow = self.advance(p, path.conservative, minutes, base_flow)
                    if shared:
                        alternative, expected_flow = sale, flow
                    else:
                        alternative, expected_flow = self.advance(central, path.central, minutes, reference_flow)
                    if (self.import_conflict(p, base_flow, flow)
                            or self.import_conflict(central, reference_flow, expected_flow)):
                        continue
                    gain = min(self.benefit(base, sale), self.benefit(reference, alternative))
                    key = round(buckets * sale.stored / capacity)
                    prior = candidates.get(key)
                    if prior is None or gain > prior.lower_gain:
                        windows = path.windows + (ExportRun(i, minutes),) if minutes else path.windows
                        candidates[key] = Path(sale, alternative, windows, gain)
            frontier = [normal, *(path for path in candidates.values() if path.windows)]
        return normal, max(frontier, key=lambda path: path.lower_gain)

    def immediate_trials(
        self, periods: list[Period], expected: list[Period], initial: float, run: ExportRun,
    ) -> tuple[BatteryExportWindow, BatteryExportWindow]:
        """Price one irrevocable command under both forecasts without future sales."""
        trial = self.report(periods, initial, (run,))[0]
        return trial, trial if expected is periods else self.report(expected, initial, (run,))[0]

    def report(
        self, periods: list[Period], initial: float, windows: tuple[ExportRun, ...],
    ) -> list[BatteryExportWindow]:
        """Attribute each addition against the preceding prefix with a normal suffix.

        Telescoping differences include displaced solar revenue and household
        imports exactly once, even when two windows share replacement energy.
        """
        result: list[BatteryExportWindow] = []
        stored = initial
        runs = dict(windows)
        capacity = self.battery["capacity_kwh"]
        for i, p in enumerate(periods):
            minutes = runs.get(i, 0)
            actual = self.flow(p, stored, minutes)
            if minutes:
                before = self.flow(p, stored, 0)
                after = actual
                imports = revenue = wear = credit_risk = displaced = cost_delta = 0.0
                conflict = False
                risk = self.risk(p, minutes)
                for j in range(i, len(periods)):
                    if j != i:
                        before = self.flow(periods[j], before.stored, 0)
                        after = self.flow(periods[j], after.stored, 0)
                    conflict |= self.import_conflict(periods[j], before, after)
                    cost_delta += after.adjusted_cost(risk if j == i else 0, before) - before.cost
                    imports += after.imports - before.imports
                    credit_risk += after.credit_risk - before.credit_risk
                    revenue += after.revenue - before.revenue
                    displaced += before.possible_pv_credit - after.possible_pv_credit
                    wear += after.wear - before.wear
                    if abs(after.stored - before.stored) < 1e-9:
                        break
                residual = (before.stored - after.stored) * self.terminal
                gain = -cost_delta - residual
                exported = self.net_export_kw(p) * minutes / 60
                end_soc = (stored - self.power * minutes / 60 / self.efficiency) * 100 / capacity
                result.append({
                    "start": p.start.isoformat(), "end": (p.start + timedelta(minutes=minutes)).isoformat(),
                    "net_grid_kw": self.net_export_kw(p), "battery_discharge_kw": self.power,
                    "net_grid_kwh": exported, "battery_to_grid_kwh": self.battery_to_grid_kwh(p, minutes),
                    "start_soc_percent": stored * 100 / capacity, "end_soc_percent": end_soc,
                    "floor_percent": self.battery["reserve_soc_percent"], "feed_in": p.sell,
                    "import_limit_conflict": conflict, "possible_displaced_pv_credit": displaced,
                    "gross_revenue": exported * p.sell, "incremental_revenue": revenue,
                    "replacement_import_cost": imports, "terminal_cost": residual, "incremental_wear": wear,
                    "uncertainty_cost": risk + credit_risk, "net_benefit": gain, "confidence": self.confidence,
                    "reason": (f"Forecast {exported:.2f} kWh net export at {p.sell * 100:.1f}¢/kWh, "
                               f"ending at {end_soc:.1f}% SOC. Incremental value ${gain:.2f}."),
                })
            stored = actual.stored
        return result


def recommendation(
    context: DecisionContext, options: Mapping[str, Any], actions: list[PlanAction],
) -> BatteryExportAdvice:
    """Assess a continuous forecast, protecting committed departures. No device permission is inferred."""
    from .battery_policy import joint_planning, planning_limit, strategies
    from .battery_schedules import ceil_minute

    b = _battery_model(context, options)
    b["reserve_soc_percent"] = max(b["reserve_soc_percent"], context.battery_export_evidence.get("reserve", 0))
    joint = joint_planning(options, context.battery_export_evidence)
    result: BatteryExportAdvice = {
        "status": "withheld", "execution_blocker": BLOCKER, "realised_benefit": None, "windows": [],
        "reason": "Incomplete or unsafe forecast, SOC or battery model.",
    }
    incumbent = context.battery_export_evidence.get("incumbent")
    if incumbent is not None:
        result["incumbent_gain"] = 0.
    if context.battery_export_evidence.get("projection_failed"):
        return {**result, "reason": "Waiting for a valid whole-home projection."}
    if any(slot.expected_hvac_load_kw or slot.upper_hvac_kw for slot in context.slots) and (
        context.climate_inputs.get("load_excludes_hvac") is not True
        or context.battery_export_evidence.get("load_excludes_hvac") is not True
    ):
        return {**result, "reason": "Household demand may already include the projected HVAC load."}
    if context.battery_export_evidence.get("soc_stale"):
        return {**result, "reason": "Battery SOC is stale or unavailable."}
    if context.battery_export_evidence.get("invalid_soc_unit"):
        return {**result, "reason": "Battery SOC must be reported as a percentage."}
    if context.battery_export_evidence.get("profile_stale"):
        return {**result, "reason": "Enphase profile is stale or unavailable."}
    if context.battery_export_evidence.get("profile_unsettled"):
        return {**result, "reason": "Waiting for a settled Enphase profile readback."}
    if context.battery_export_evidence.get("extension_unsafe"):
        return {**result, "reason": "Forecast coverage is unreliable through the EV departure horizon."}
    if context.battery_export_evidence.get("gateway_unsettled"):
        return {**result, "reason": "Mapped gateway readback is unavailable or pending."}
    if options.get(CONF_ENPHASE_CONTROL_ENABLED) and any(
        a.asset == ActionAsset.ENPHASE and a.desired_state.get("profile") != context.enphase_self_consumption_profile
        for a in actions
    ):
        return {**result, "reason": "A planned Enphase profile change conflicts with discharge."}
    gateway = context.export_limit
    if gateway.get("ownership", {}).get("pending") or gateway.get("feedback", {}).get("pending"):
        return {**result, "reason": "Awaiting confirmation of a gateway export limit change."}
    if gateway.get("reason") in ("export_tariff_overlap_or_duration", "export_tariff_ambiguous_duration"):
        return {**result, "reason": "Gateway protection requires non-overlapping 30-minute feed-in forecast rows."}
    if gateway and not (gateway.get("feedback_ready") and (gateway.get("ready") or
            gateway.get("reason") == "export_limit_change_rate_limited")):
        return {**result, "reason": "Gateway export limit is unavailable or unsettled."}
    if context.current_enphase_profile and context.current_enphase_profile == context.enphase_ai_profile:
        return {**result, "reason": "AI Optimisation can make discharge schedules read-only."}
    evidence = context.battery_export_evidence
    confidence = min(context.forecast_confidence, evidence.get("extension_confidence", 1.0))
    if (context.input_health != InputHealth.HEALTHY or not 0 < confidence <= 1
            or not 0 <= b["soc_percent"] <= 100 or not 0 <= b["reserve_soc_percent"] <= 100
            or b["capacity_kwh"] <= 0 or b["max_discharge_kw"] <= 0):
        return result
    try:
        periods = _periods(context, options, actions)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        # Incomplete allocation metadata cannot invalidate unrelated device plans.
        return result
    if context.battery_export_evidence.get("load_excludes_ev") is not True and (
        any(slot.expected_ev_load_kw for slot in context.slots)
        or any(a.asset == ActionAsset.EV and a.desired_state.get("allocated_slots") for a in actions)
    ):
        return {**result, "reason": "Household demand may already include the planned EV charge."}
    if not periods:
        return result
    if evidence.get("profile_conflict") or not all(p.available for p in periods) or context.active_overrides:
        return {**result, "reason": "Requires uninterrupted Self-Consumption without manual overrides."}
    target = context.created_at + timedelta(hours=options[CONF_PLANNING_HORIZON_HOURS])
    ev_target = context.ev_target_soc_percent
    if (context.ev_ready_by and ev_target is not None and context.ev_connected is not False
            and (context.current_ev_soc_percent is None or context.current_ev_soc_percent < ev_target)):
        from .planner_ev import _next_ready_by

        ready = _next_ready_by(context.created_at, context.ev_ready_by, context.local_timezone)
        if periods[-1].start + timedelta(hours=periods[-1].hours) < ready:
            return {**result, "reason": "Forecast ends before the committed EV departure."}
        target = max(target, ready)
    periods = [replace(p, hours=min(p.hours, (target - p.start).total_seconds() / 3600))
               for p in periods if p.start < target]
    requested = (target - context.created_at).total_seconds() / 3600
    covered = sum(p.hours for p in periods)
    shortfall = max(0., requested - covered)
    efficiency = sqrt(b["round_trip_efficiency"])
    initial = b["capacity_kwh"] * b["soc_percent"] / 100
    floor = b["capacity_kwh"] * b["reserve_soc_percent"] / 100
    # Value residual deliverable energy at the duration-weighted import tariff.
    terminal = efficiency * sum(max(p.buy, 0) * p.hours for p in periods) / sum(p.hours for p in periods)
    site_limit = evidence.get("grid_limit_kw", options[CONF_GRID_IMPORT_LIMIT_KW])
    model = Model(b, efficiency, floor, b["max_discharge_kw"], options[CONF_BATTERY_WEAR_COST],
                  terminal, confidence, site_limit)
    active_end = evidence.get("active_discharge_end", context.created_at)
    remaining = (active_end - context.created_at).total_seconds() / 60
    # Round new starts. Owned operations are separately repriced through fractional minutes.
    if joint or remaining <= 0:
        earliest = evidence.get("earliest_schedule", context.created_at)
        adjusted = []
        for period in periods:
            # Preserve the ordinary flow up to the first executable minute.
            at = ceil_minute(max(period.start, earliest))
            delay = min(period.hours, (at - period.start).total_seconds() / 3600)
            if delay:
                adjusted.append(replace(period, hours=delay, wait=True))
            if delay < period.hours:
                adjusted.append(replace(period, start=at, hours=period.hours - delay))
        periods = adjusted
    if joint:
        from .battery_optimisation import optimise

        model.import_limit = planning_limit(options, site_limit)
        allowed = strategies(options, execute=False)
        if context.battery_export_evidence.get("schedule_ready"):
            allowed &= set(context.battery_export_evidence["schedule_ready"])
        advice = optimise(model, periods, initial, allowed, incumbent)
        advice["coverage_shortfall_hours"] = shortfall
        return advice
    result["coverage_hours"] = covered
    result["coverage_shortfall_hours"] = shortfall
    expected = periods
    if any(p.net != p.expected_net_kw for p in periods):
        expected = [replace(p, net=p.expected_net_kw) for p in periods]
    normal, best = model.optimise(periods, expected, initial, remaining)
    if options.get(CONF_BATTERY_DISCHARGE) is True and best.windows and best.windows[0].period_index == 0:
        trials = model.immediate_trials(periods, expected, initial, best.windows[0])
        limiting = min(trials, key=lambda t: (not t["import_limit_conflict"], t["net_benefit"]))
        result["discharge"] = {**limiting, "dispatch_trials": [
            {"benefit": t["net_benefit"], "battery": t["battery_to_grid_kwh"], "grid": t["net_grid_kwh"]}
            for t in trials
        ]}
    gain = best.lower_gain
    conservative_gain = model.benefit(normal.conservative, best.conservative)
    expected_gain = model.benefit(normal.central, best.central)
    baseline, scenario = normal.conservative, best.conservative
    clears_margin = gain >= MIN_GAIN - 1e-10  # Ignore floating-point noise at the exact minimum.
    if clears_margin and expected_gain < conservative_gain:
        periods, baseline, scenario = expected, normal.central, best.central
    result.update({
        "deliverable_kwh": max(0., (scenario if clears_margin else baseline).stored - floor) * efficiency,
        "status": "retain", "baseline_cost": baseline.cost, "net_benefit": 0.0,
        "terminal_value_per_kwh": terminal, "baseline_end_soc_percent": baseline.stored * 100 / b["capacity_kwh"],
        "timing": "retain",
        "reason": f"Retain energy. Net gain after replacement, wear and risk is below ${MIN_GAIN:.2f}.",
    })
    if options.get(CONF_BATTERY_DISCHARGE) is True:
        result["execution_blocker"] = "Requires verified weekly schedules and discharge authority."
    if clears_margin:
        windows = model.report(periods, initial, best.windows)
        result.update({
            "central_net_benefit": expected_gain, "conservative_net_benefit": conservative_gain,
            "timing": "now" if best.windows[0].period_index == 0 else "later",
            "scenario_end_soc_percent": scenario.stored * 100 / b["capacity_kwh"],
            "status": "planned", "windows": windows, "net_benefit": gain, "risk_adjusted_cost": scenario.cost,
            "reason": f"{windows[0]['reason']} Total forecast benefit ${gain:.2f}.",
        })
    elif minutes := max(model.choices(periods[0], initial)):
        # Show the opportunity cost of an immediate full-duration sale, even
        # when no export path clears the margin. Never put it on the calendar.
        trial, central_trial = model.immediate_trials(periods, expected, initial, ExportRun(0, minutes))
        if central_trial["import_limit_conflict"] or (
            not trial["import_limit_conflict"] and central_trial["net_benefit"] < trial["net_benefit"]
        ):
            trial = central_trial
        result["immediate_trial"] = trial
        if trial["import_limit_conflict"]:
            result["reason"] = "Retain energy. Selling now would increase time above the site import limit."
        elif 0 < trial["incremental_revenue"] < trial["replacement_import_cost"]:
            result["reason"] = (
                f"Retain energy. Selling now for an extra ${trial['incremental_revenue']:.2f} "
                f"would add ${trial['replacement_import_cost']:.2f} in later imports."
            )
    else:
        result["reason"] = "Retain energy. No immediate export fits the tariff, reserve and site limits."
    return result
