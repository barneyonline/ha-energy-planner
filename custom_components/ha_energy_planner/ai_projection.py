"""Compile and validate explicit AI schedules without searching for alternatives."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from . import battery_policy
from .ai_climate import climate_available_from, maximum_preparation, preparation_context, recovery_boundary
from .ai_ownership import control_signature, ev_load_evidence_usable, local_tariff_window, minimum_window
from .ai_schedule import (
    AUDIT_RATIONALES,
    Intent,
    Schedule,
    ScheduleError,
    ev_power_kw,
    joint_rationale_code,
    schedule_intervals,
    uncapped_intervals,
)
from .climate_inputs import finite, instant
from .climate_models import ClimateSetting, ClimateTrajectory
from .climate_optimizer import revalidate_fixed_windows
from .const import (
    AI_CONTINUATION,
    AI_END,
    AI_ESTIMATED_PRECONDITIONING,
    AI_WINDOW,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_DEFAULT_READY_BY,
    CONF_DRY_RUN,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_EARLIEST_START,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_EV_SOC_PER_KWH,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HVAC_POLICY,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_PLANNER_ENABLED,
    CONF_PLANNING_INTERVAL_MINUTES,
    HVAC_CAPABILITY_ISSUES,
)
from .constraints import ConstraintValidator
from .ev import effective_ev_soc_per_kwh
from .ev_modes import AUTO, GREEN, GREEN_OPERATION, NOW, OFF, green_window, mode_action, vehicle_ready
from .ev_runtime import allocation_deadline
from .export_limit_cooldown import interval as export_change_interval
from .export_limit_policy import adjacent_export_pair, assumed_export_limit_watts, block_time, export_action
from .hvac_direction import mode_allowed
from .models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    DecisionSlot,
    EnergyPlan,
    InputHealth,
    OccupancyState,
    PlanAction,
)
from .ownership import OwnershipState
from .planner import DryRunPlanner
from .planner_battery import _battery_model, self_consumption_step
from .planner_confidence import asset_meets_confidence_threshold
from .planner_ev import _ev_earliest_start, _next_ready_by
from .planner_hvac import HVAC_PRECONDITION_PROJECTED_LOAD_KW
from .planning_grid import slot_end
from .preconditioning import planning_status
from .thermal_model import thermal_hvac_load_kw
from .zone_temperature import feedback_missing

_Window = tuple[Intent, datetime, list[tuple[DecisionSlot, datetime, datetime]]]


def permitted_targets(context: DecisionContext, options: dict[str, Any]) -> dict[str, str]:
    """Advertise enabled control areas that have adequate current evidence."""
    targets: dict[str, str] = {}
    if (options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True
            and context.export_limit.get("ready") is True):
        targets["export_limit"] = "export"
    if (context.input_health not in {InputHealth.HEALTHY, InputHealth.DEGRADED}
            or (context.current_battery_soc_percent is None and context.ev_evidence.get("has_battery", True))
            or (context.current_battery_soc_percent is not None
                and context.current_battery_soc_percent < float(options[CONF_BATTERY_MIN_SOC_PERCENT]))):
        return targets
    available = context.ev_evidence.get("ai_supported_areas", ("ev", "hvac", "enphase"))
    if (
        options.get(CONF_EV_CONTROL_ENABLED) is True and context.ev_policy_allowed
        and "ev" in available and asset_meets_confidence_threshold(ActionAsset.EV, context, options)
        and context.ev_connected is True and context.current_ev_soc_percent is not None
        and context.ev_target_soc_percent is not None and 0 < context.ev_target_soc_percent <= 100
        and context.current_ev_soc_percent < context.ev_target_soc_percent and ev_power_kw(context, options) > 0
        and ev_load_evidence_usable(context)
        and not context.ev_evidence.get("vehicle_suspended")
        and not any(override.kind == "manual_ev_charging" for override in context.active_overrides)
    ):
        mode = context.ev_evidence.get("vehicle_mode", AUTO)
        if mode == AUTO:
            targets["charge_ev"] = "vehicle"
        if (mode in {AUTO, GREEN} and context.ev_evidence.get("green_supported")
                and context.ev_evidence.get("power_capability") is not None):
            targets[GREEN_OPERATION] = "vehicle"
    if context.current_battery_soc_percent is None:
        return targets
    if (
        options.get(CONF_CLIMATE_CONTROL_ENABLED) is True and options.get(CONF_HVAC_POLICY) != "observe"
        and (context.occupancy_state == OccupancyState.OCCUPIED or (
            context.occupancy_state == OccupancyState.AWAY and options.get(CONF_HVAC_PRECONDITION_WHILE_AWAY) is True
        ))
        and maximum_preparation(options) > timedelta(0)
        and "hvac" in available and asset_meets_confidence_threshold(ActionAsset.DAIKIN, context, options)
        and context.current_hvac_mode is not None and not feedback_missing(context)
        and not context.hvac_control.get("required_evidence_lost")
        and not any(override.kind == "manual_hvac" for override in context.active_overrides)
    ):
        targets.update({mode: "climate" for mode in ("heat", "cool") if mode_allowed(options, mode)})
    if (not context.battery_export_evidence.get("schedule_ready")
            and options.get(CONF_ENPHASE_CONTROL_ENABLED) is True and context.current_enphase_profile
            and "enphase" in available and asset_meets_confidence_threshold(ActionAsset.ENPHASE, context, options)):
        targets["battery_profile"] = "battery"
    return targets


def _split_slots(
    context: DecisionContext, schedule: Schedule | None, minutes: int, owned_ends: dict[str, datetime],
) -> None:
    """Keep forecast values while splitting calculations at proposed boundaries."""
    intents = schedule.actions if schedule is not None else ()
    boundaries = {*owned_ends.values(), *(time for intent in intents for time in (intent.start, intent.end))}
    slots: list[DecisionSlot] = []
    for slot in context.slots:
        end = slot_end(slot, minutes)
        points = [slot.valid_at, *sorted(time for time in boundaries if slot.valid_at < time < end), end]
        slots.extend(replace(slot, valid_at=start, end_at=stop)
                     for start, stop in zip(points, points[1:], strict=False))
    context.slots = slots


def _ev_action(
    context: DecisionContext, planner: DryRunPlanner, intent: Intent, end: datetime,
    intervals: list[tuple[DecisionSlot, datetime, datetime]], current_soc: float, emergency_spend: float,
) -> tuple[PlanAction, float, float]:
    options = dict(planner.options)
    ready_by = _next_ready_by(
        context.created_at, context.ev_ready_by or str(options[CONF_DEFAULT_READY_BY]), context.local_timezone,
    )
    earliest_start = _ev_earliest_start(
        context.created_at, ready_by, str(options.get(CONF_EV_EARLIEST_START, "None")), context.local_timezone,
    )
    if max(intent.start, context.created_at) < earliest_start or intent.end > ready_by:
        raise ScheduleError("ai_ev_outside_charging_window")
    power = ev_power_kw(context, options)
    if power <= 0:
        raise ScheduleError("ai_ev_power_unavailable")
    target = float(context.ev_target_soc_percent or 0)
    if not 0 < target <= 100 or current_soc >= target:
        raise ScheduleError("ai_ev_target_reached_or_invalid")
    soc_per_kwh, source = effective_ev_soc_per_kwh(
        planner.ev_charge_calibration, float(options[CONF_EV_SOC_PER_KWH]),
        charging_entity_id=planner.ev_charging_entity_id, soc_entity_id=planner.ev_soc_entity_id,
        charge_rate_kw=power,
    )
    normal_limit = float(options[CONF_EV_MAX_IMPORT_PRICE]) if options[CONF_EV_PRICE_LIMIT_ENABLED] else float("inf")
    allocations = []
    first_price = intervals[0][0].import_price
    assert first_price is not None
    for slot, begins, ends in intervals:
        assert slot.import_price is not None
        hours = (ends - begins).total_seconds() / 3600
        if slot.import_price > normal_limit:
            # Cheap acquisitions have no premium lease in the executor.
            if first_price <= normal_limit or slot.import_price > float(options.get("ev_emergency_price", 0)):
                raise ScheduleError("ai_ev_price_limit")
        slot.project_load(ev_kw=power)
        added = min(max(target - current_soc, 0), hours * power * soc_per_kwh)
        current_soc += added
        allocations.append({
            "valid_at": begins.isoformat(), "end_at": ends.isoformat(), "charge_kw": power,
            "interval_start": begins.isoformat(), "interval_end": ends.isoformat(), "energy_kwh": hours * power,
            "physical_power_kw": power, "added_soc_percent": added, "import_price": slot.import_price,
        })
    action = PlanAction(
        f"{context.plan_id}-ai-ev-{intent.start.isoformat()}", context.plan_id, intent.start, end,
        ActionAsset.EV, ActionKind.EV_SCHEDULE, {
            "charging_required_now": True, "charging_observed": context.ev_charging,
            "ai_vehicle_session": context.ev_session_generation,
            "charging_reason": "ai_schedule", "projected_load_kw_now": power, "allocated_slots": allocations,
            "target_soc_percent": target, "ready_by_utc": ready_by.isoformat(), "ready_by": context.ev_ready_by,
            "soc_per_kwh": soc_per_kwh, "soc_per_kwh_source": source,
            "infeasible": current_soc < target, "max_attainable_soc_percent": round(current_soc, 3),
            "price_limit": normal_limit if options[CONF_EV_PRICE_LIMIT_ENABLED] else None,
            **planner._ev_power_command(context, {"physical_power_by_time": {}}, True),
        }, ["ev_connection", "ev_price_policy", "grid_import_limit"], ["ai_schedule"], None,
        context.forecast_confidence,
    )
    if first_price > normal_limit:
        when = max(intent.start, context.created_at)
        action.desired_state[AI_END] = intent.end.isoformat()
        deadline, rate, reason = allocation_deadline(
            action, options, {"emergency_spend": emergency_spend,
                              "budget_uncertain": context.ev_evidence.get("budget_uncertain")},
            when, first_price,
        )
        if reason or deadline is None or deadline < intent.end:
            raise ScheduleError("ai_ev_price_limit")
        emergency_spend += rate * (intent.end - when).total_seconds() / 3600
    return action, current_soc, emergency_spend


def _climate_actions(
    context: DecisionContext, planner: DryRunPlanner, windows: list[_Window],
    retained: dict[int, ClimateSetting], validation_contexts: dict[tuple[ActionAsset, datetime], DecisionContext],
) -> tuple[list[PlanAction], dict[str, Any]]:
    if not windows:
        return [], {}
    indices = {slot.valid_at: index for index, slot in enumerate(context.slots)}
    fixed: dict[int, ClimateSetting] = {}
    actions = []
    for intent, end, intervals in windows:
        temperature = intent.temperature_c
        assert temperature is not None
        if intent.end - intent.start > maximum_preparation(dict(planner.options)):
            raise ScheduleError("ai_hvac_maximum_lead")
        if max(context.created_at, intent.start) < climate_available_from(context):
            raise ScheduleError("ai_hvac_release_hold")
        release = recovery_boundary(context, dict(planner.options), intent.end)
        if release is None:
            raise ScheduleError("ai_hvac_recovery_coverage")
        at_start = preparation_context(
            context, dict(planner.options), intent.operation, indices[intervals[0][0].valid_at], fixed=retained | fixed,
        )
        if at_start is None:
            raise ScheduleError("ai_hvac_trajectory_unproven")
        action = planner.hvac_policy._hvac_control_action(
            at_start, intent.start, end, phase="preconditioning", mode=intent.operation,
            target=temperature, period_start=intent.end, period_end=release, precondition_end=intent.end,
            baseline_price=float(intervals[-1][0].import_price or 0), precondition_min_price_delta=0,
            suppression_min_price_delta=0,
        )
        setting = ClimateSetting.resolve(intent.operation, temperature, action.desired_state)
        if isinstance(setting, str):
            raise ScheduleError("ai_hvac_trajectory_unproven")
        validation_contexts[action.asset, action.execute_not_before] = at_start
        for slot, _, _ in intervals:
            fixed[indices[slot.valid_at]] = setting
            slot.project_load(hvac_kw=action.desired_state["projected_hvac_load_kw"], reserve_only=True)
        actions.append(action)
    result = revalidate_fixed_windows(
        context, dict(planner.options), context.climate_engine.get("model", {}), fixed,
        retained_windows=retained,
    )
    if result is None:
        raise ScheduleError("ai_hvac_trajectory_unproven")
    trajectory, baseline, saving = result
    for slot, (power, upper) in zip(context.slots, trajectory.power_bounds(), strict=True):
        slot.upper_hvac_kw = upper
        slot.project_load(hvac_kw=power)
    actions[0].expected_cost_delta = saving
    return actions, {
        "proposed": _comfort_outcome(context, trajectory),
        "normal_operation": _comfort_outcome(context, baseline),
    }


def _comfort_outcome(context: DecisionContext, trajectory: ClimateTrajectory | None) -> dict[str, float] | None:
    """Summarize forecast comfort without retaining full or room-specific paths."""
    if trajectory is None or not trajectory.temperatures:
        return None
    low, high = context.occupied_temperature_low_c, context.occupied_temperature_high_c
    if low is None or high is None:
        return None
    occupied_from = instant(context.climate_inputs.get("arrival"))
    occupied = [
        value for slot, value in zip(context.slots, trajectory.temperatures, strict=True)
        if slot.occupied is True or (slot.occupied is None and (
            context.occupancy_state == OccupancyState.OCCUPIED or
            (occupied_from is not None and slot.valid_at >= occupied_from)
        ))
    ]
    result = {"min_temperature_c": round(min(trajectory.temperatures), 2),
              "max_temperature_c": round(max(trajectory.temperatures), 2)}
    if occupied:
        result["occupied_shortfall_c"] = round(max(0, low - min(occupied), max(occupied) - high), 2)
    return result


def _retained_climate_windows(
    context: DecisionContext, planner: DryRunPlanner, *, end: datetime | None, record: dict[str, Any],
) -> dict[int, ClimateSetting]:
    """Carry an owned setting and its active demand through the recorded end."""
    if end is None or end <= context.created_at:
        return {}
    settings = record.get("intent")
    setting = None
    if isinstance(settings, dict):
        mode = settings.get("hvac_mode")
        if mode in ("heat", "cool") and (target := finite(settings.get("target_temperature"))) is not None:
            setting = ClimateSetting.from_intent(mode, target, settings.get("zones", {}))
    minutes = int(planner.options[CONF_PLANNING_INTERVAL_MINUTES])
    load = thermal_hvac_load_kw(planner.hvac_policy.thermal_model, HVAC_PRECONDITION_PROJECTED_LOAD_KW)
    load = max(load, finite(record.get("estimated_hvac_kw")) or 0)
    fixed = {}
    for index, slot in enumerate(context.slots):
        if slot.valid_at < end and slot_end(slot, minutes) > context.created_at:
            slot.project_load(hvac_kw=load, reserve_only=True)
            if setting is not None:
                fixed[index] = setting
    return fixed


def _export_watts(intent: Intent) -> int | None:
    return 0 if intent.setting == "zero" else None


def _project_export_blocks(context: DecisionContext, intent: Intent) -> None:
    """Clip both new and retained tariff evidence to the authorized interval."""
    watts = _export_watts(intent)
    for block in context.export_limit.get("blocks", ()):
        start = max(block_time(block["start"]), intent.start)
        stop = min(block_time(block["end"]), intent.end)
        if block["watts"] == watts and start < stop and stop > context.created_at:
            context.export_limit["scheduled_blocks"].append({
                **block, "start": start.isoformat(), "end": stop.isoformat(),
            })


def _export_action(
    context: DecisionContext, intent: Intent, end: datetime, minutes: int, options: dict[str, Any],
) -> PlanAction:
    watts = _export_watts(intent)
    blocks = context.export_limit.get("blocks", [])
    hold = minimum_window(ActionAsset.ENPHASE_EXPORT_LIMIT, options)
    pair = (watts is None and adjacent_export_pair(blocks, max(context.created_at, intent.start), hold)
            and intent.end == block_time(blocks[1]["end"]))
    for block in blocks:
        if (block["watts"] == watts and (block["price"] < 0) == (watts == 0)
                and block_time(block["start"]) <= intent.start
                and (pair or intent.end <= block_time(block["end"]))):
            if intent.end - max(intent.start, context.created_at) < hold:
                raise ScheduleError("ai_export_cooldown")
            if watts is None:
                # Removing the cap must be safe even if no other discretionary
                # action runs. Load from a proposed EV or HVAC start is no guarantee.
                for slot, _, _ in uncapped_intervals(context, intent, minutes, options):
                    slot.confirmed_export_cap_kw = None
            _project_export_blocks(context, intent)
            action = export_action(context.plan_id, block, blocks[1] if pair else None)
            return replace(action, execute_not_before=intent.start, execute_not_after=end)
    raise ScheduleError("ai_export_tariff_mismatch")


def _battery_projection(
    context: DecisionContext, planner: DryRunPlanner,
    windows: list[_Window],
    *, owned_end: datetime | None, saved_profile: str | None, continuing: set[Intent],
) -> list[PlanAction]:
    """Share battery capacity across all windows and value the resulting flows."""
    options = planner.options
    battery = _battery_model(context, options)
    capacity = battery["capacity_kwh"]
    if capacity <= 0 or context.current_battery_soc_percent is None:
        if windows:
            raise ScheduleError("ai_battery_takeover_unproven")
        return []
    stored = capacity * context.current_battery_soc_percent / 100
    upper_stored = stored
    self_consumption = context.enphase_self_consumption_profile or context.enphase_arbitrage_profile
    def baseline_profile(at: datetime) -> str | None:
        # The local schedule manager owns the authorised transition. Preserve
        # any existing profile reservation and its distinct restoration target.
        if owned_end is None and context.battery_export_evidence.get("schedule_ready"):
            return self_consumption
        profile = saved_profile if owned_end is not None and at >= owned_end else context.current_enphase_profile
        return profile if profile in {self_consumption, context.enphase_full_backup_profile} else None
    actions: list[PlanAction] = []
    slots = iter(context.slots)
    slot = next(slots, None)
    minutes = int(options[CONF_PLANNING_INTERVAL_MINUTES])

    def project_slot(sample: DecisionSlot, start: datetime, stop: datetime, profile: str | None) -> None:
        nonlocal stored, upper_stored
        hours = (stop - start).total_seconds() / 3600
        if hours <= 0:
            return
        if battery_policy.enabled(options) and profile != self_consumption:
            # Include post-ownership restoration while waiting for the provider.
            # An unknown restored profile cannot inherit today's Self-Consumption.
            context.battery_export_evidence["profile_conflict"] = True
        pv, load = sample.pv_forecast_kw, sample.baseline_load_forecast_kw
        if profile is None or pv is None or load is None:
            # The provider's own profile may charge without notice. Reserve
            # possible energy before claiming headroom for a later acquisition.
            upper_stored = min(capacity, upper_stored + hours * battery["max_charge_kw"])
            return
        flexible = sample.projected_ev_load_kw + sample.projected_hvac_load_kw
        flexible += float(context.ev_evidence.get("ai_other_ev_kw", 0))
        net = (load + flexible - pv) * hours
        stored, after = self_consumption_step(battery, stored, net, hours, discharge=profile == self_consumption)
        # Avoid promising headroom that depends on a future discharge or load.
        conservative_surplus = min(pv, battery["max_charge_kw"]) * hours
        upper_stored, _ = self_consumption_step(
            battery, upper_stored, -conservative_surplus, hours, discharge=False,
        )
        sample.projected_battery_kw = (after - net) / hours
        sample.projected_battery_soc_percent = stored / capacity * 100

    for intent, end, intervals in windows:
        first = intervals[0][0]
        while slot is not None and slot.valid_at < first.valid_at:
            project_slot(slot, max(slot.valid_at, context.created_at), slot_end(slot, minutes),
                         baseline_profile(slot.valid_at))
            slot = next(slots, None)
        restored_baseline = intent in continuing or (owned_end is not None and intent.start >= owned_end)
        other_ev_kw = float(context.ev_evidence.get("ai_other_ev_kw", 0))
        scoped = replace(
            context,
            current_enphase_profile=saved_profile if restored_baseline else context.current_enphase_profile,
            current_battery_soc_percent=max(stored, upper_stored) / capacity * 100,
            slots=[
                replace(
                    sample, valid_at=start, end_at=stop,
                    projected_ev_load_kw=sample.projected_ev_load_kw + other_ev_kw,
                    export_price=0.0 if assumed_export_limit_watts(context, start) == 0 else sample.export_price,
                )
                for sample, start, stop in intervals
            ],
        )
        candidate = planner._enphase_action(scoped, intent.start, end)
        if candidate is None or candidate.kind != ActionKind.SET_PROFILE or not self_consumption:
            raise ScheduleError("ai_battery_takeover_unproven")
        actions.append(candidate)
        for sample, start, stop in intervals:
            project_slot(sample, start, stop, self_consumption)
            slot = next(slots, None)
    while slot is not None:
        project_slot(slot, slot.valid_at, slot_end(slot, minutes), baseline_profile(slot.valid_at))
        slot = next(slots, None)
    return actions


def _bind_action(
    context: DecisionContext, action: PlanAction, intent: Intent, continuing: dict[Intent, dict[str, Any]],
) -> PlanAction:
    action.action_id = f"{context.plan_id}-ai-{action.asset}-{intent.start.isoformat()}"
    action.desired_state[AI_END] = intent.end.isoformat()
    action.desired_state[AI_WINDOW] = intent.start.isoformat()
    if (record := continuing.get(intent)) is not None:
        if control_signature(action) != record.get("intent"):
            raise ScheduleError("ai_control_window_reserved")
        prior = instant(record.get("end"))
        assert prior is not None
        action.desired_state[AI_CONTINUATION] = prior.isoformat()
        action.execute_not_after = min(action.execute_not_after, prior)
    return action


@dataclass(frozen=True, slots=True)
class _ProjectionAuthority:
    """Keep provider and ownership evidence identical across both projections."""

    status: str
    revision: int | None
    ownership: OwnershipState | None
    active_ends: dict[str, datetime]
    new_response: bool
    active_windows: dict[str, dict[str, Any]]


def _describe_schedule(
    plan: EnergyPlan, schedule: Schedule | None, authority: _ProjectionAuthority, *,
    local: bool, provider_targets: set[str], battery_evidence: bool,
) -> None:
    """Show provider priorities alongside local preparation without implying execution."""
    code = schedule.display_code(provider_targets, battery_evidence=battery_evidence) if schedule else None
    reserved = (authority.active_ends.get("climate", plan.created_at) > plan.created_at
                and local_tariff_window(authority.active_windows.get("climate", {})))
    if local or reserved:
        source = "local_tariff" if local else "local_tariff_reserved"
        code = joint_rationale_code(source, code) if provider_targets and code else source
    message = AUDIT_RATIONALES[code] if code is not None else None
    plan.decision_audit.update({
        "source": "ai", "ai_status": authority.status, "ai_revision": authority.revision,
        "ai_rationale_code": code, "ai_rationale": message,
    })
    if schedule is not None and message:
        plan.summary = message


def project(
    planner: DryRunPlanner, original: DecisionContext, schedule: Schedule | None, *,
    status: str, revision: int | None = None, ownership: OwnershipState | None = None,
    active_ends: dict[str, datetime] | None = None, new_response: bool = False,
    active_windows: dict[str, dict[str, Any]] | None = None,
) -> tuple[EnergyPlan, DecisionContext]:
    """Admit the provider plan before considering a local tariff window."""
    authority = _ProjectionAuthority(
        status, revision, ownership, active_ends or {}, new_response, active_windows or {},
    )
    try:
        plan, context = _project(planner, original, schedule, authority)
    except ScheduleError as error:
        if schedule is not None:
            raise
        # A local fallback can also fail validation. Never retry a rejected local
        # command or leave an older successful plan on display.
        context = deepcopy(original)
        context.battery_export_evidence["projection_failed"] = True
        plan = planner.render_plan(context, [])
        plan.status = "unavailable"
        plan.summary = "Waiting for safe EV control."
        plan.decision_audit.update(source="ai", ai_status=str(error))
        return plan, context
    if (schedule is None or "climate" in authority.active_ends
            or any(intent.target == "climate" for intent in schedule.actions)
            or not planner.hvac_policy.permits_estimated_preparation(original)
            or original.hvac_control.keys() - {"released_until"}
            or HVAC_CAPABILITY_ISSUES.intersection(original.input_issues)
            or not ev_load_evidence_usable(original)):
        return plan, context

    options = dict(planner.options)
    targets = permitted_targets(original, options)
    if "climate" not in targets.values():
        return plan, context

    # Use the unsplit tariff grid. Only preparation is authorised here.
    # Normal thermostat control resumes at its end instead of adopting a
    # separate peak suppression action or claiming measured energy savings.
    candidate = deepcopy(original)
    action = planner.hvac_policy.tariff_preparation(candidate)
    if action is None:
        context.climate_legacy_decision = candidate.climate_legacy_decision
        climate = plan.device_plans["climate"]
        climate["preconditioning"] = planning_status(
            context, plan.actions, plan.mode, climate["preconditioning"]["summary"], options,
        )
        return plan, context
    desired = action.desired_state
    if targets.get(desired.get("hvac_mode", "")) != "climate":
        return plan, context
    start = action.execute_not_before
    end = desired["precondition_end"]
    desired[AI_WINDOW] = start.isoformat()
    desired[AI_END] = end.isoformat()
    desired[AI_ESTIMATED_PRECONDITIONING] = True
    desired["projected_hvac_load_kw"] = max(
        desired["projected_hvac_load_kw"], original.current_hvac_power_kw or 0,
    )
    try:
        if blocker := desired.get("zone_control_blocked"):
            raise ScheduleError(blocker)
        if end - max(start, original.created_at) < minimum_window(ActionAsset.DAIKIN, options):
            raise ScheduleError("ai_action_dwell")
        combined, projected = _project(planner, original, schedule, authority, local=action)
    except ScheduleError as error:
        plan.device_plans["climate"]["preconditioning"].update(
            status="blocked", reason=str(error), summary="Local preconditioning failed a joint safety check.",
            next_step="Check the reported constraint before the next planning window.",
        )
        return plan, context
    combined.device_plans["climate"]["preconditioning"].update(
        power_source_type="estimated", planning_source="local_tariff",
        thermal_timing=candidate.climate_legacy_decision.get("thermal_timing", {}),
        direction=candidate.climate_legacy_decision.get("direction", {}),
    )
    return combined, projected


def _project(
    planner: DryRunPlanner, original: DecisionContext, schedule: Schedule | None,
    authority: _ProjectionAuthority, *, local: PlanAction | None = None,
) -> tuple[EnergyPlan, DecisionContext]:
    """Make an independent projection and admit only a jointly valid plan."""
    ownership = authority.ownership
    context = deepcopy(original)
    options = dict(planner.options)
    minutes = int(options[CONF_PLANNING_INTERVAL_MINUTES])
    targets = permitted_targets(context, options)
    actions: list[PlanAction] = []
    provider_targets: set[str] = set()
    validation_contexts: dict[tuple[ActionAsset, datetime], DecisionContext] = {}
    owned_ends = authority.active_ends
    if context.export_limit:
        context.export_limit["scheduled_blocks"] = []
        if (export_end := owned_ends.get("export")) is not None:
            context.export_limit["owned_until"] = export_end.isoformat()
    if battery_policy.enabled(options):
        context.battery_export_evidence["other_ev_kw"] = context.ev_evidence.get("ai_other_ev_kw", 0)
        context.battery_export_evidence["grid_limit_kw"] = context.ev_evidence.get(
            "ai_grid_limit_kw", options[CONF_GRID_IMPORT_LIMIT_KW],
        )
    reserved_ev = float(context.ev_evidence.get("ai_reserved_ev_kw", 0))
    ev_load = reserved_ev
    if context.ev_charging is True:
        ev_load = max(ev_load, float(options[CONF_EV_CHARGE_RATE_KW]))
    ev_end = owned_ends.get("vehicle") if reserved_ev > 0 else None
    if ev_end is not None and ev_end <= context.created_at:
        ev_end = None
    if schedule is not None or owned_ends:
        _split_slots(context, schedule, minutes, owned_ends)
    battery_end = owned_ends.get("battery")
    saved_profile = ownership.enphase_profile if ownership is not None else None
    selected = context.ev_evidence.get("vehicle_mode", AUTO)
    local_ev = selected in {NOW, OFF} or selected == GREEN and schedule is None and authority.status in {
        "ai_provider_unavailable", "ai_provider_failed", "ai_timeout",
    }
    can_plan = (options.get(CONF_PLANNER_ENABLED) and options.get(CONF_EV_CONTROL_ENABLED)
                and vehicle_ready(context, selected) and "vehicle" not in owned_ends)
    held_until = instant(context.ev_evidence.get("green_hold_until"))
    if ev_load:
        for slot in context.slots:
            if ev_end is None or slot.valid_at < ev_end:
                slot.project_load(ev_kw=ev_load, reserve_only=True)
    if context.current_hvac_mode not in {None, "off"} and context.current_hvac_power_kw:
        for slot in context.slots:
            slot.project_load(hvac_kw=context.current_hvac_power_kw, reserve_only=True)
    retained_climate = _retained_climate_windows(
        context, planner, end=owned_ends.get("climate"), record=authority.active_windows.get("climate", {}),
    )
    if schedule is not None or (ev_end is not None and context.ev_charging is True):
        current_soc = float(context.current_ev_soc_percent or 0)
        # Green can continue after departure. Use the full energy for later
        # windows, but only energy delivered before ready-by for readiness.
        departure_soc = current_soc
        ready_by = _next_ready_by(
            context.created_at, context.ev_ready_by or str(options[CONF_DEFAULT_READY_BY]), context.local_timezone,
        )
        completion = None
        if ev_end is not None and context.ev_charging is True:
            renewed_at = min(
                (intent.start for intent in (schedule.actions if schedule else ()) if intent.target == "vehicle"
                 and intent.start < ev_end and intent.end >= ev_end
                 and (authority.new_response or intent.end != ev_end)),
                default=ev_end,
            )
            hours = max((renewed_at - context.created_at).total_seconds(), 0) / 3600
            rate = float(context.ev_evidence.get("ai_soc_per_kwh", options[CONF_EV_SOC_PER_KWH]))
            target = float(context.ev_target_soc_percent or 100)
            # Keep the full peak for grid safety. A retained Green window can
            # deliver only what both its original intent and live amps allow.
            delivery_kw = reserved_ev
            saved = authority.active_windows.get("vehicle", {}).get("intent")
            if isinstance(saved, dict) and saved.get("vehicle_mode") == GREEN:
                requested = finite(saved.get("projected_load_kw_now")) or 0.0
                cap = context.ev_evidence.get("power_capability")
                live_kw = cap.power(cap.current * cap.kw_per_unit) if cap and cap.unit == "A" else 0.0
                delivery_kw = max(0.0, min(reserved_ev, requested, live_kw))
            soc_per_hour = delivery_kw * rate
            if 0 < target - current_soc <= hours * soc_per_hour:
                duration = (target - current_soc) / soc_per_hour
                completion = (context.created_at + timedelta(hours=duration)).isoformat()
            # A retained reservation protects headroom until expiry, but
            # contributes energy only while delivery is actually projected.
            if context.current_ev_soc_percent is not None and current_soc < target and delivery_kw > 0:
                until = datetime.fromisoformat(completion) if completion else renewed_at
                for slot in context.slots:
                    if slot.valid_at < until:
                        slot.expected_ev_kw = delivery_kw
                        slot.expected_ev_until = until
            before_departure = min(hours, (ready_by - context.created_at).total_seconds() / 3600)
            departure_soc += min(max(target - current_soc, 0), before_departure * soc_per_hour)
            current_soc += min(max(target - current_soc, 0), hours * soc_per_hour)
    if schedule is not None:
        emergency_spend = float(context.ev_evidence.get("emergency_spend", 0))
        battery_windows: list[_Window] = []
        vehicle_windows: list[_Window] = []
        climate_windows: list[_Window] = []
        continuing: dict[Intent, dict[str, Any]] = {}
        previous_end: dict[str, datetime] = {}
        if (export_end := owned_ends.get("export")) and context.export_limit.get("feedback_ready"):
            if (watts := context.export_limit.get("feedback", {}).get("watts")) is not None:
                for slot in context.slots:
                    if slot_end(slot, minutes) <= export_end:
                        slot.confirmed_export_cap_kw = float(watts) / 1000
        if battery_end is not None and saved_profile is not None:
            for slot in context.slots:
                if slot.valid_at >= battery_end:
                    slot.planned_battery_profile = saved_profile
        # Establish the tariff setting before valuing the EV, climate and battery
        # windows. Keep chronological order within each area.
        order = {"export": 0, "vehicle": 1, "climate": 2, "battery": 3}
        assets = {"export": ActionAsset.ENPHASE_EXPORT_LIMIT, "vehicle": ActionAsset.EV,
                  "climate": ActionAsset.DAIKIN, "battery": ActionAsset.ENPHASE}
        for intent in sorted(schedule.actions, key=lambda item: (order[item.target], item.start)):
            dispatch_start = (max(intent.start, context.created_at)
                              if intent.operation == GREEN_OPERATION else intent.start)
            end = min(intent.end, dispatch_start + timedelta(minutes=minutes))
            owned_end = owned_ends.get(intent.target)
            if (owned_end is not None and not authority.new_response
                    and intent.end == owned_end and owned_end > context.created_at):
                provider_targets.add(intent.target)
                previous_end[intent.target] = owned_end
                if intent.operation == "export_limit":
                    _project_export_blocks(context, intent)
                continue
            if end <= context.created_at:
                if authority.new_response:
                    raise ScheduleError("ai_execution_window_elapsed")
                continue
            if owned_end is not None and intent.start < owned_end:
                record = authority.active_windows.get(intent.target)
                if (record is None or not record.get("intent") or intent.end < owned_end
                        or intent.operation == GREEN_OPERATION
                        or owned_end <= context.created_at):
                    raise ScheduleError("ai_control_window_reserved")
                if intent.target == "climate":
                    original_start = instant(record.get("start"))
                    if original_start is None or intent.end - original_start > maximum_preparation(options):
                        raise ScheduleError("ai_hvac_maximum_lead")
                continuing[intent] = record
            if targets.get(intent.operation) != intent.target:
                raise ScheduleError("ai_target_no_longer_available")
            dwell = minimum_window(assets[intent.target], options)
            if intent.target == "export":
                dwell = timedelta(seconds=export_change_interval(options))
            prior_end = previous_end.get(intent.target) or (owned_end if intent not in continuing else None)
            if prior_end is not None and intent.start - prior_end < dwell:
                raise ScheduleError("ai_action_dwell")
            provider_targets.add(intent.target)
            previous_end[intent.target] = intent.end
            if intent.operation == "export_limit":
                action = _export_action(context, intent, end, minutes, options)
            else:
                intervals = schedule_intervals(context, intent, minutes)
                if intent.operation == GREEN_OPERATION:
                    dwell = green_window(
                        options, restarting=bool(context.ev_charging and intent.start <= context.created_at),
                    )
                if intent.end - max(intent.start, context.created_at) < dwell:
                    raise ScheduleError("ai_ev_dwell" if intent.target == "vehicle" else "ai_action_dwell")
                if intent.target == "vehicle":
                    if held_until and max(intent.start, context.created_at) < held_until:
                        raise ScheduleError("ai_control_window_reserved")
                    vehicle_windows.append((intent, end, intervals))
                    continue
                elif intent.operation in {"heat", "cool"}:
                    climate_windows.append((intent, end, intervals))
                    continue
                else:
                    if context.enphase_self_consumption_profile is None:
                        context.enphase_self_consumption_profile = context.enphase_arbitrage_profile
                    for slot, _, _ in intervals:
                        slot.planned_battery_profile = context.enphase_self_consumption_profile
                    battery_windows.append((intent, end, intervals))
                    continue
            actions.append(_bind_action(context, action, intent, continuing))
        climate_actions, comfort = _climate_actions(
            context, planner, climate_windows, retained_climate, validation_contexts,
        )
        if not climate_actions:
            normal = planner.project_existing_climate(context, retained_climate)
            if "climate" not in owned_ends and {"heat", "cool"} & targets.keys():
                baseline = _comfort_outcome(context, normal)
                comfort = {"proposed": baseline, "normal_operation": baseline}
        actions.extend(_bind_action(context, action, row[0], continuing) for action, row in zip(
            climate_actions, climate_windows, strict=True,
        ))
        if local is not None:
            desired = local.desired_state
            window = Intent(desired["hvac_mode"], "climate", local.execute_not_before,
                            desired["precondition_end"], desired["target_temperature"], None)
            for slot, _, _ in schedule_intervals(context, window, minutes):
                slot.project_load(hvac_kw=desired["projected_hvac_load_kw"])
            actions.append(local)
        for intent, end, intervals in vehicle_windows:
            if intent.operation == "charge_ev":
                initial_soc = current_soc
                action, current_soc, emergency_spend = _ev_action(
                    context, planner, intent, end, intervals, current_soc, emergency_spend,
                )
                departure_soc = current_soc
                desired = action.desired_state
                if not desired["infeasible"]:
                    duration = (current_soc - initial_soc) / (desired["projected_load_kw_now"] * desired["soc_per_kwh"])
                    completion = (intervals[0][1] + timedelta(hours=duration)).isoformat()
                actions.append(_bind_action(context, action, intent, continuing))
                continue
            if current_soc >= float(context.ev_target_soc_percent or 0):
                raise ScheduleError("ai_ev_target_reached_or_invalid")
            green = mode_action(context, options, GREEN, start=intent.start, end=intent.end, initial_soc=current_soc)
            desired = green.desired_state
            if (not desired["charging_required_now"]
                    or desired["allocation_run_end"] != (
                        desired["optimization"]["estimated_completion"] or intent.end.isoformat()
                    )):
                raise ScheduleError("ai_ev_power_unavailable")
            if intent.start < ready_by:
                departure_soc = desired["max_attainable_soc_percent"]
            completion = desired["optimization"]["estimated_completion"]
            current_soc = (desired["target_soc_percent"] if completion else
                           current_soc + sum(row["added_soc_percent"] for row in desired["allocated_slots"]))
            desired["ai_vehicle_session"] = context.ev_session_generation
            actions.append(_bind_action(context, green, intent, continuing))
        if can_plan and local_ev:
            immediate = mode_action(context, options, selected)
            actions.append(immediate)
            if selected == NOW:
                departure_soc = immediate.desired_state["max_attainable_soc_percent"]
                completion = immediate.desired_state["optimization"]["estimated_completion"]
        actions.extend(_bind_action(context, action, row[0], continuing) for action, row in zip(
            _battery_projection(context, planner, battery_windows, owned_end=battery_end, saved_profile=saved_profile,
                                continuing=set(continuing)),
            battery_windows, strict=True,
        ))
        for action in actions:
            if action.asset == ActionAsset.EV and action.desired_state.get("vehicle_mode") != OFF:
                target = action.desired_state["target_soc_percent"]
                action.desired_state.update(infeasible=departure_soc < target, max_attainable_soc_percent=departure_soc)
    else:
        if retained_climate:
            planner.project_existing_climate(context, retained_climate)
        if can_plan and local_ev:
            immediate = mode_action(context, options, selected)
            if not immediate.desired_state.get("preserve_current"):
                actions.append(immediate)
        _battery_projection(
            context, planner, [], owned_end=battery_end, saved_profile=saved_profile, continuing=set(),
        )
    plan = planner.render_plan(context, actions, climate_projected=schedule is not None or bool(retained_climate))
    if (context.current_enphase_profile and context.current_battery_soc_percent is not None
            and any(slot.projected_battery_soc_percent is None for slot in context.slots)):
        # A vendor-managed profile can change site energy flows independently.
        # Pricing and load coverage are still available for area admission.
        plan.estimated_daily_cost = None
    validator = ConstraintValidator({**options, CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: False})
    for action in actions:
        when = max(action.execute_not_before, context.created_at)
        validating_ownership = ownership
        if ownership and action.asset == ActionAsset.ENPHASE and AI_CONTINUATION in action.desired_state:
            validating_ownership = replace(ownership, enphase_profile_changed_at=None)
        at_start = validation_contexts.get((action.asset, action.execute_not_before), context)
        if violations := validator.validate_action(at_start, plan, action, now=when, ownership=validating_ownership):
            raise ScheduleError(violations[0])
    # A local Off command only removes load. Existing battery or site-limit
    # violations cannot be remedied by dropping this stop. Keep all joint
    # checks when the plan also contains a provider command.
    stop_only = len(actions) == 1 and actions[0].desired_state.get("vehicle_mode") == OFF
    if not stop_only and any(action.asset != ActionAsset.ENPHASE_EXPORT_LIMIT for action in actions):
        if violations := validator.validate_plan(context, plan):
            raise ScheduleError(violations[0])
    if schedule is not None:
        if options.get(CONF_CLIMATE_CONTROL_ENABLED):
            plan.device_plans.setdefault("climate", {})["ai_comfort"] = comfort or {
                "proposed": None, "normal_operation": None,
            }
        if (options.get(CONF_EV_CONTROL_ENABLED) and context.current_ev_soc_percent is not None
                and context.ev_target_soc_percent is not None):
            plan.device_plans.setdefault("ev", {})["ai_readiness"] = {
                "projected_soc_percent": round(departure_soc, 3),
                "estimated_completion": completion,
                "owned_until": ev_end.isoformat() if ev_end else None,
                "target_soc_percent": context.ev_target_soc_percent,
                "shortfall_percent": round(max(float(context.ev_target_soc_percent or 0) - departure_soc, 0), 3),
            }
    elif local_ev and actions:
        plan.decision_audit["local_ev_only"] = True
        plan.summary = "Local EV control · " + selected.replace("_", " ")
    else:
        plan.status = "unavailable"
        plan.summary = "Waiting for a valid AI schedule."
        if ActionAsset.ENPHASE_EXPORT_LIMIT in plan.control_area_health:
            plan.control_area_health[ActionAsset.ENPHASE_EXPORT_LIMIT]["ready"] = False
    _describe_schedule(
        plan, schedule, authority, local=local is not None, provider_targets=provider_targets,
        battery_evidence=context.current_battery_soc_percent is not None,
    )
    return plan, context
