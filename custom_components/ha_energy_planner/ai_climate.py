"""Advisory comparisons for AI preconditioning, independent of dispatch permission."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, TypedDict

from .climate_economics import site_cost
from .climate_inputs import finite, instant
from .climate_learning import feedback_reading, observed_temperature
from .climate_models import OBSERVATION_MINUTES, ClimateSetting, ClimateTrajectory
from .climate_optimizer import baseline_mode, comfort_valid, recovery_valid, simulate, slot_end
from .const import (
    CONF_AI_TIMEOUT_SECONDS,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_MIN_SAVING,
    CONF_HVAC_PRECONDITION_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA,
    CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA,
    CONF_HVAC_THERMAL_LEARNING_ENABLED,
    CONF_PLANNING_INTERVAL_MINUTES,
)
from .models import DecisionContext
from .planning_grid import slot_end as interval_end
from .thermal_learning import timing
from .zone_control import desired_fields
from .zone_temperature import bounds, room_progress, temperatures

OBJECTIVE = (
    "Use the building as thermal storage before expensive periods. Compare normal operation with shallow "
    "and deep preparation. Prefer the lowest supported comfortable cooling target or highest heating target "
    "when it meaningfully reduces peak demand and net cost. Use cheap or negative prices and surplus solar, "
    "allowing for lost exports. Work backwards from the price rise using the slowest room's required minutes, "
    "outdoor forecast, learned power, drift and past shortfalls. If timing_limited is true, the example "
    "uses the configured fallback within available time. Start earlier if needed. Respect every room's "
    "limits, minimum cycle, recovery and battery reserve. Aim to reach the room targets by peak_start. "
    "Never lower a room target to compensate for an equipment offset. "
    "Avoid marginal changes, overshoot and wasted runtime. "
    "Peak temperatures assume normal control after release. Coast minutes estimate passive comfort only, "
    "not a command to disable equipment. Savings are estimates over the forecast before other new actions. "
    "Compare peak_hvac_kwh and savings. Reject examples failing comfort, recovery or minimum_saving. "
    "Copy the example target_c into the action field temperature_c. Equipment compensation is applied locally. "
    "Prefer a meaningful benefit over normal operation and check that recovery and terminal battery energy "
    "are preserved. If unsupported, leave climate unchanged. "
)


@dataclass(frozen=True, slots=True)
class PriceWindow:
    """A contiguous cheaper interval followed by an exclusive-end peak."""

    prepare_start: int
    peak_start: int
    peak_end_exclusive: int


def recovery_boundary(context: DecisionContext, options: dict[str, Any], end: datetime) -> datetime | None:
    """Require the first release boundary and a full cycle of recovery coverage."""
    minutes = int(options[CONF_PLANNING_INTERVAL_MINUTES])
    minimum = timedelta(minutes=int(options[CONF_HVAC_MIN_CYCLE_MINUTES]))
    release = next((slot.valid_at for slot in context.slots if slot.valid_at > end), None)
    if (release is None or release - end > timedelta(minutes=minutes)
            or not any(interval_end(slot, minutes) >= end + minimum for slot in context.slots)):
        return None
    return release


def _preparation_margin(options: dict[str, Any]) -> timedelta:
    """Allow for provider latency before the minimum equipment cycle."""
    return timedelta(minutes=options[CONF_HVAC_MIN_CYCLE_MINUTES], seconds=options[CONF_AI_TIMEOUT_SECONDS])


def maximum_preparation(options: dict[str, Any]) -> timedelta:
    """A zero base disables preparation even if a learned maximum is configured."""
    base = options[CONF_HVAC_PRECONDITION_LEAD_MINUTES]
    return timedelta(minutes=options[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES] if base else 0)


def climate_available_from(context: DecisionContext) -> datetime:
    """Preserve the comfort handoff even after device ownership ends."""
    hold = instant(context.hvac_control.get("released_until"))
    return max(context.created_at, hold or context.created_at)


def price_window(context: DecisionContext, options: dict[str, Any]) -> PriceWindow | None:
    """Find the first rise with a full contiguous cycle cheaper than the peak."""
    slots = context.slots
    cycle = _preparation_margin(options)
    maximum = maximum_preparation(options)
    available_from = climate_available_from(context)
    delta = max(options[CONF_HVAC_PRECONDITION_MIN_PRICE_DELTA], options[CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA])
    for index, slot in enumerate(slots):
        price = slot.import_price
        if price is None:
            continue
        start = index
        base = price
        while start:
            prior = slots[start - 1]
            if (prior.valid_at < available_from or slot.valid_at - prior.valid_at > maximum
                    or prior.import_price is None or prior.import_price >= price
                    or slot_end(context, start - 1, options) != slots[start].valid_at):
                break
            start -= 1
            base = min(base, prior.import_price)
        if (slot.valid_at - max(slots[start].valid_at, context.created_at) < cycle
                or price - base + 1e-9 < delta or recovery_boundary(context, options, slot.valid_at) is None):
            continue
        end = index + 1
        while end < len(slots):
            following = slots[end].import_price
            if (following is None or following <= base
                    or following - base + 1e-9 < options[CONF_HVAC_SUPPRESSION_MIN_PRICE_DELTA]
                    or slot_end(context, end - 1, options) != slots[end].valid_at):
                break
            end += 1
        return PriceWindow(start, index, end)
    return None


def _coast(value: float, low: float, high: float, drift: float | None, duration: float) -> float | None:
    """Limit the linear passive estimate to the observed price period."""
    if drift is None:
        return None
    if not low <= value <= high:
        return 0.0
    if not drift:
        return duration
    remaining = high - value if drift > 0 else value - low
    return round(min(duration, 60 * remaining / abs(drift)), 1)


class RoomPrediction(TypedDict):
    """Allowlisted thermal metrics for a single anonymous room."""

    low_c: float | None
    high_c: float | None
    temperature: float | None
    target: float | None
    rate_c_per_hour: float | None
    passive_drift_c_per_hour: float | None
    required_minutes: float | None


def preparation_context(
    context: DecisionContext, options: dict[str, Any], mode: str, start: int,
    *, baseline: ClimateTrajectory | None = None, fixed: dict[int, ClimateSetting] | None = None,
) -> DecisionContext | None:
    """Choose future zone power from the preceding trajectory, leaving live readings intact."""
    if not start or not context.climate_inputs.get("zone_topology", {}).get("supported"):
        return context
    if baseline is None:
        baseline = simulate(
            context, context.climate_engine.get("model", {}), options,
            mode=baseline_mode(context, fixed, mode), fixed_windows=fixed,
        )
        if baseline is None:
            return None
    zones = {
        key: {**room, "temperature": baseline.zones[key][start - 1]}
        for key, room in context.climate_inputs["zones"].items()
    }
    return replace(context, created_at=context.slots[start].valid_at,
                   climate_inputs={**context.climate_inputs, "zones": zones}, climate_legacy_decision={})


def target_timing(
    context: DecisionContext, options: dict[str, Any], mode: str, target: float | None, deadline: float | None,
) -> dict[str, Any]:
    """Evaluate rates for this equipment regime and use the candidate target for unmapped rooms."""
    prediction = timing(context, options, mode, deadline_minutes=deadline, target=target)
    if not options[CONF_HVAC_THERMAL_LEARNING_ENABLED]:
        for row in prediction["zones"].values():
            row.update(required_minutes=None, rate_c_per_hour=None, passive_drift_c_per_hour=None)
    return prediction


def compare_and_adjust_timing(
    context: DecisionContext, options: dict[str, Any], mode: str, ordered: list[float],
    peak: PriceWindow | None, zones: dict[str, RoomPrediction],
) -> dict[str, Any] | None:
    """Compare deepest-first targets and clear invalidated timing in the supplied room predictions."""
    if not peak or not ordered or context.hvac_control.keys() - {"released_until"}:
        return None
    if (context.ev_evidence.get("ai_owned_until") or context.ev_evidence.get("ai_reserved_ev_kw")
            or context.ev_charging):
        return None
    # Price settled export feedback without assuming any new tariff commands.
    context = replace(context, export_limit={**context.export_limit, "scheduled_blocks": []})
    prepare_start, peak_start, peak_end_exclusive = peak.prepare_start, peak.peak_start, peak.peak_end_exclusive
    slots = context.slots
    peak_start_at = slots[peak_start].valid_at
    peak_end_at = slot_end(context, peak_end_exclusive - 1, options)
    duration = (peak_end_at - peak_start_at).total_seconds() / 60
    minimum = _preparation_margin(options)
    fallback = timedelta(minutes=options[CONF_HVAC_PRECONDITION_LEAD_MINUTES])

    def latest_start(duration: timedelta) -> int:
        start = peak.prepare_start
        while start + 1 < peak_start and peak_start_at - slots[start + 1].valid_at >= duration:
            start += 1
        return start

    result: dict[str, Any] = {"peak_start": peak_start_at.isoformat(), "peak_end": peak_end_at.isoformat()}
    model = context.climate_engine["model"]
    cache: dict[Any, Any] = {}
    normal_mode = baseline_mode(context, None, mode)
    if normal_mode != mode and qualified_active_power(context.climate_engine, normal_mode) is None:
        return None
    baseline = simulate(context, model, options, mode=normal_mode, cache=cache)
    if baseline is None or (base_cost := site_cost(context, baseline.powers_kw, options)) is None:
        return None
    rooms = temperatures(context) or {"head": {}}

    def summary(run: ClimateTrajectory) -> list[dict[str, Any]]:
        rows = []
        for key, room in rooms.items():
            info = zones[key]
            path = run.zones.get(key, run.temperatures)
            low, high = bounds(context, room)
            assert low is not None and high is not None
            initial = path[peak_start - 1]
            rows.append({
                "peak_start_c": round(initial, 2), "peak_end_c": round(path[peak_end_exclusive - 1], 2),
                "coast_minutes_in_peak": _coast(initial, low, high, info["passive_drift_c_per_hour"], duration),
            })
        return rows

    def peak_energy(run: ClimateTrajectory) -> float:
        return round(sum(
            run.powers_kw[i] * float((slot_end(context, i, options) - slots[i].valid_at).total_seconds()) / 3600
            for i in range(peak_start, peak_end_exclusive)
        ), 4)

    result["normal"] = {"zones": summary(baseline), "saving_vs_normal": 0.0, "peak_hvac_kwh": peak_energy(baseline)}
    # A comfort-band midpoint may already be warmer than the room when cooling.
    halfway = (baseline.temperatures[peak_start - 1] + ordered[0]) / 2
    candidates = [("deep", ordered[0])]
    if len(ordered) > 1:
        candidates.append(("shallow", min(ordered[1:], key=lambda value: abs(value - halfway))))
    else:
        result.update(shallow=None, shallow_unavailable="single_supported_target")

    def projected_command(target: float, lead: timedelta) -> tuple[int, DecisionContext, dict[str, Any]]:
        prepare_start = latest_start(max(minimum, lead))
        at_start = preparation_context(context, options, mode, prepare_start, baseline=baseline)
        assert at_start is not None
        fields = desired_fields(at_start, mode, target, "preconditioning", record=False)
        return prepare_start, at_start, fields

    deep_setting = None
    deep_zone_targets: dict[str, float] = {}
    for label, target in candidates:
        if label == "deep":
            times = [room["required_minutes"] for room in zones.values()]
        else:
            deadline = (peak_start_at - context.created_at).total_seconds() / 60
            shallow = target_timing(context, options, mode, target, deadline)["zones"]
            times = [finite(shallow[key]["required_minutes"]) for key in rooms]
        required = max((value for value in times if value is not None), default=0)
        maximum_minutes = maximum_preparation(options).total_seconds() / 60
        lead = fallback if None in times else timedelta(minutes=min(required, maximum_minutes))
        prepare_start, at_start, fields = projected_command(target, lead)
        if at_start is not context and fields.get("zone_power") != desired_fields(
            context, mode, target, "preconditioning", record=False,
        ).get("zone_power"):
            times = [None] * len(times)
            if label == "deep":
                result["airflow_changed"] = True
                for room in zones.values():
                    room["rate_c_per_hour"] = room["required_minutes"] = None
            prepare_start, _, fields = projected_command(target, fallback)
        available = (peak_start_at - slots[prepare_start].valid_at).total_seconds() / 60
        timing_evidence = {
            "prepare_from": slots[prepare_start].valid_at.isoformat(), "timing_limited": None in times,
            "required_minutes_exceed_window": None if None in times else required > available,
        }
        if label == "deep":
            result.update(timing_evidence)
        result[label] = None
        setting = ClimateSetting.resolve(mode, target, fields)
        if isinstance(setting, str):
            result[f"{label}_unavailable"] = setting
            continue
        if not setting.supports_whole_system_pricing:
            result[f"{label}_unavailable"] = "zone_subset_economic_model_unvalidated"
            continue
        if setting == deep_setting:
            result["shallow_unavailable"] = (
                "same_equipment_target" if fields.get("zone_targets", {}) == deep_zone_targets
                else "zone_setpoint_difference_unpriced"
            )
            break
        fixed = dict.fromkeys(range(prepare_start, peak_start), setting)
        run = simulate(context, model, options, mode=normal_mode, fixed_windows=fixed, cache=cache)
        if run is None or (cost := site_cost(context, run.powers_kw, options)) is None:
            result[f"{label}_unavailable"] = "trajectory_or_cost_unavailable"
            continue
        if label == "deep":
            deep_setting = setting
            deep_zone_targets = fields.get("zone_targets", {})
        saving = base_cost.cost - cost.cost
        result[label] = {
            **timing_evidence, "room_minutes": times,
            "target_c": target, "equipment_target_c": setting.equipment_target, "zones": summary(run),
            "saving_vs_normal": round(saving, 4),
            "meets_minimum_saving": saving > 0 and saving >= float(options[CONF_HVAC_MIN_SAVING]),
            "peak_hvac_kwh": peak_energy(run),
            "comfort_ok": comfort_valid(context, run, baseline, options), "recovery_ok": recovery_valid(run, baseline),
            "terminal_battery_delta_kwh": round(cost.terminal_battery_kwh - base_cost.terminal_battery_kwh, 3),
        }
    return result


def qualified_active_power(engine: dict[str, Any], mode: str) -> float | None:
    """Use measured model power only for a qualified mode."""
    status = engine.get("modes", {}).get(mode, {})
    if not status.get("ready") or status.get("blockers"):
        return None
    physical = engine.get("model", {}).get("physical", {}).get(mode, {})
    return finite(physical.get("active_power"))


def last_preparation(context: DecisionContext) -> dict[str, Any] | None:
    """Compare a continuous preparation with the first reading after release."""
    rows = context.climate_engine.get("observations", [])
    for end in range(len(rows), 0, -1):
        previous = rows[end - 1]
        transition = previous.get("transition_sample")
        if not transition and end == len(rows):
            continue
        after = transition or feedback_reading(rows[end])
        finish = instant(after.get("at"))
        target = finite(previous.get("preparation_target_c"))
        mode = feedback_reading(previous).get("mode")
        if ((after.get("provenance") not in ("washout", "normal") and not after.get("coasting"))
                or target is None
                or mode not in ("heat", "cool") or finish is None
                or not timedelta(0) <= context.created_at - finish <= timedelta(days=7)):
            continue
        start = end
        while start > 0:
            row = rows[start - 1]
            if (feedback_reading(row).get("mode") != mode or row.get("preparation_target_c") != target
                    or row.get("provenance") != "planner"):
                break
            intervals = end - start if transition else end - start + 1
            if instant(row.get("at")) != finish - timedelta(minutes=OBSERVATION_MINUTES * intervals):
                return None
            start -= 1
        if start == end:
            return None
        samples = [feedback_reading(row) for row in rows[start:end]] + [after]
        first, after = samples[0], samples[-1]
        rooms = temperatures(context)
        changes = []
        for key in rooms or ["head"]:
            before_room = first.get("zones", {}).get(key, {}) if rooms else first
            readings = [observed_temperature(row, key if rooms else None) for row in samples]
            if None in readings:
                return None
            initial, final = readings[0], readings[-1]
            assert initial is not None and final is not None
            limit, reached = room_progress(mode, final, before_room if rooms else {}, target)
            changes.append({
                "start_c": initial, "end_c": final, "target_c": limit, "change_c": round(final - initial, 2),
                "reached": reached,
            })
        first_at = instant(first["sampled_at"])
        last_at = instant(after["sampled_at"])
        assert first_at is not None and last_at is not None
        elapsed = round((last_at - first_at).total_seconds() / 60, 2)
        return {"mode": mode, "observed_minutes": elapsed, "zones": changes}
    return None
