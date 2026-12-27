"""Bounded Home Assistant AI Task contract for joint energy schedules."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import import_module
from math import isfinite
from typing import Any

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import selector

from . import battery_policy
from .ai_climate import (
    OBJECTIVE,
    RoomPrediction,
    compare_and_adjust_timing,
    last_preparation,
    price_window,
    qualified_active_power,
    target_timing,
)
from .ai_ownership import minimum_window
from .climate_inputs import instant
from .climate_optimizer import supported_targets
from .const import (
    CONF_AI_TIMEOUT_SECONDS,
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
    CONF_BATTERY_USABLE_CAPACITY_KWH,
    CONF_BATTERY_WEAR_COST,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_DEFAULT_READY_BY,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_EARLIEST_START,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_EV_SOC_PER_KWH,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HOUSEHOLD_LOAD,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_MIN_SAVING,
    CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PRIORITY_WEIGHTS,
    CONF_PV_FORECAST,
)
from .ev_modes import GREEN_OPERATION, green_capacities, green_window
from .export_limit_cooldown import interval as export_change_interval
from .export_limit_policy import adjacent_export_pair, block_time
from .forecast_calibration import solar_holdout_mape_percent
from .models import ActionAsset, ActionKind, DecisionContext, DecisionSlot, OccupancyState, OutcomeResult
from .planner_ev import _ev_earliest_start, _next_ready_by
from .planning_grid import slot_end
from .zone_temperature import bounds, temperatures

MAX_ACTIONS = 32
MAX_REQUEST_BYTES = 196_608
RATIONALES = {
    "lower_cost": "The model prioritised lower energy cost.",
    "use_solar": "The model prioritised available solar generation.",
    "ready_by": "The model prioritised the vehicle readiness target.",
    "comfort": "The model prioritised configured comfort.",
    "battery_reserve": "The model prioritised battery reserve.",
    "lower_carbon": "The model prioritised lower carbon intensity.",
    "no_opportunity": "The model found no suitable action.",
    "limited_evidence": "The model identified limited planning evidence.",
}
LOCAL_RATIONALES = {
    "local_tariff_reserved": "A local tariff preconditioning window remains reserved pending its safety checks.",
    "local_tariff": "Local tariff rules added preconditioning with estimated power to the accepted AI schedule.",
}
DISPLAY_RATIONALES = {
    **RATIONALES,
    "no_action": "The model proposed no device changes.",
    "elapsed": "No proposed device changes remain.",
    "export_action": "The model proposed changing the export limit.",
    "device_actions": "The model proposed device actions without a matching explanation.",
}


def joint_rationale_code(local: str, provider: str) -> str:
    """Build the shared display and audit key for a combined schedule."""
    return f"{local}_{provider}"


AUDIT_RATIONALES = {
    **DISPLAY_RATIONALES, **LOCAL_RATIONALES,
    **{joint_rationale_code(local, provider): f"{message} {explanation}"
       for local, message in LOCAL_RATIONALES.items()
       for provider, explanation in DISPLAY_RATIONALES.items() if provider != "no_opportunity"},
}
OPERATIONS = ("charge_ev", GREEN_OPERATION, "heat", "cool", "battery_profile", "export_limit")
_ACTION_KEYS = {"operation", "target", "start", "end", "temperature_c", "setting"}


class ScheduleError(ValueError):
    """A response or schedule could not be used. The message is a local code."""


class InvalidScheduleReply(ScheduleError):
    """The provider returned a reply that failed local schedule decoding."""


@dataclass(frozen=True, slots=True)
class Intent:
    """An untrusted action that passed structural checks."""

    operation: str
    target: str
    start: datetime
    end: datetime
    temperature_c: float | None
    setting: str | None


@dataclass(frozen=True, slots=True)
class Schedule:
    """A decoded schedule tied locally to its originating request."""

    actions: tuple[Intent, ...]
    rationale: str

    def display_code(self, targets: set[str], *, battery_evidence: bool) -> str:
        """Describe only provider windows still proposed or reserved."""
        required = {"ready_by": "vehicle", "comfort": "climate"}.get(self.rationale)
        if self.rationale == "battery_reserve" and (
            not battery_evidence or any(action.target == "battery" for action in self.actions)
        ):
            required = "battery"
        if (required and required not in targets) or (self.actions and not targets):
            if not targets:
                return "elapsed" if self.actions else "no_action"
            return "export_action" if targets == {"export"} else "device_actions"
        return self.rationale


def _instant(value: Any) -> datetime:
    if type(value) is not str or len(value) > 35 or "T" not in value:
        raise ScheduleError("ai_invalid_time")
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            return stamp.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise ScheduleError("ai_invalid_time")


def decode_schedule(
    response: Any, *, targets: dict[str, str], start: datetime, end: datetime,
) -> Schedule:
    """Check types, labels, time coverage and consistency independently of AI Task."""
    if not isinstance(response, dict) or not isinstance(data := response.get("data"), dict):
        raise ScheduleError("ai_invalid_response")
    if data.keys() != {"version", "outcome", "rationale", "actions"}:
        raise ScheduleError("ai_invalid_response")
    if type(data["version"]) not in (float, int) or data["version"] != 1:
        raise ScheduleError("ai_invalid_version")
    rows = data["actions"]
    outcome = data["outcome"]
    rationale = data["rationale"]
    if type(rationale) is not str or rationale not in RATIONALES:
        raise ScheduleError("ai_invalid_rationale")
    if not isinstance(rows, list) or len(rows) > MAX_ACTIONS:
        raise ScheduleError("ai_invalid_action_count")
    if outcome != ("schedule" if rows else "no_action"):
        raise ScheduleError("ai_invalid_outcome")
    actions: list[Intent] = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() - _ACTION_KEYS:
            raise ScheduleError("ai_invalid_action")
        operation, target = row.get("operation"), row.get("target")
        if type(operation) is not str or type(target) is not str or targets.get(operation) != target:
            raise ScheduleError("ai_unsupported_target")
        begins, ends = _instant(row.get("start")), _instant(row.get("end"))
        if not start <= begins < ends <= end:
            raise ScheduleError("ai_action_outside_horizon")
        temp, setting = _number(row.get("temperature_c")), row.get("setting")
        if operation in {"heat", "cool"}:
            if temp is None or not 5 <= temp <= 40 or setting is not None:
                raise ScheduleError("ai_invalid_temperature")
        elif row.get("temperature_c") is not None or setting not in {
            "charge_ev": (None,), GREEN_OPERATION: (None,),
            "battery_profile": ("arbitrage",),
            "export_limit": ("zero", "disabled"),
        }[operation]:
            raise ScheduleError("ai_invalid_setting")
        actions.append(Intent(operation, target, begins, ends, temp, setting))
    actions.sort(key=lambda item: (item.start, item.target))
    previous_end: dict[str, datetime] = {}
    for action in actions:
        if action.start < previous_end.get(action.target, start):
            raise ScheduleError("ai_overlapping_actions")
        previous_end[action.target] = action.end
    if actions and rationale == "no_opportunity":
        raise ScheduleError("ai_invalid_rationale")
    return Schedule(tuple(actions), rationale)


def schedule_structure() -> dict[str, Any]:
    """Describe the service response using Home Assistant selectors."""
    def choice(options: list[str]) -> dict[str, Any]:
        return {"select": {"options": options}}

    return {
        "version": {"required": True, "selector": {"number": {"min": 1, "max": 1}}},
        "outcome": {"required": True, "selector": choice(["schedule", "no_action"])},
        "rationale": {"required": True, "selector": choice(list(RATIONALES))},
        "actions": {"required": True, "selector": {"object": {
            "multiple": True,
            "fields": {
                "operation": {"required": True, "selector": choice(list(OPERATIONS))},
                "target": {"required": True, "selector": {"text": {}}},
                "start": {"required": True, "selector": {"text": {}}},
                "end": {"required": True, "selector": {"text": {}}},
                "temperature_c": {"selector": {"number": {"min": 5, "max": 40}}},
                "setting": {"selector": choice(["arbitrage", "zero", "disabled"])},
            },
        }}},
    }


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and abs(value) < 1e12 and isfinite(value) else None


def recent_results(audit: list[dict[str, Any]], now: datetime) -> list[dict[str, str]]:
    """Share only recent AI execution codes, never raw audit details."""
    return [
        {"at": at.isoformat(), "kind": row["kind"], "result": row["result"]}
        for row in audit[-32:]
        if row.get("decision_source") == "ai" and row.get("kind") in ActionKind
        and row.get("result") in OutcomeResult and row["result"] != OutcomeResult.PENDING
        and (at := instant(row.get("attempted_at"))) is not None
        and timedelta(0) <= now - at <= timedelta(hours=24)
    ][-5:]


def forecast_errors(calibration: dict[str, Any], load_details: dict[str, Any]) -> dict[str, float | None]:
    """Allowlist aggregate forecast errors for scheduled requests."""
    validation = load_details.get("validation") if (
        load_details.get("status") == "ready" and not load_details.get("fallback_applied")
    ) else None
    load_error = _number(validation.get("mae_kw")) if isinstance(validation, dict) else None
    return {
        "solar_holdout_mape_percent": solar_holdout_mape_percent(calibration),
        "load_validation_mae_kw": load_error if load_error is not None and load_error >= 0 else None,
    }


def ev_power_kw(context: DecisionContext, options: dict[str, Any]) -> float:
    """Return the same feasible charging rate for authoring and projection."""
    power = float(options[CONF_EV_CHARGE_RATE_KW])
    if capability := context.ev_evidence.get("power_capability"):
        return float(capability.power(power))
    return 0.0 if context.ev_evidence.get("power_limit_mapped") else power


def confirmed_export_setting(context: DecisionContext) -> str | None:
    """Return the supported setting established by gateway feedback."""
    feedback = context.export_limit.get("feedback", {})
    confirmed = None
    if context.export_limit.get("feedback_ready") and "watts" in feedback:
        if feedback["watts"] is None:
            confirmed = "disabled"
        elif feedback["watts"] == 0:
            confirmed = "zero"
    return confirmed


def schedule_intervals(
    context: DecisionContext, intent: Intent, minutes: int,
) -> list[tuple[DecisionSlot, datetime, datetime]]:
    covered = max(intent.start, context.created_at)
    intervals = []
    for slot in context.slots:
        start = max(intent.start, context.created_at, slot.valid_at)
        end = min(intent.end, slot_end(slot, minutes))
        if start >= end:
            continue
        if start != covered or any(
            value is None for value in (
                slot.import_price, slot.export_price, slot.pv_forecast_kw, slot.baseline_load_forecast_kw,
            )
        ):
            raise ScheduleError("ai_action_forecast_gap")
        intervals.append((slot, start, end))
        covered = end
    if covered < intent.end:
        raise ScheduleError("ai_action_forecast_gap")
    return intervals


def uncapped_intervals(
    context: DecisionContext, intent: Intent, minutes: int, options: dict[str, Any],
) -> list[tuple[DecisionSlot, datetime, datetime]]:
    """Require coverage and safe unrestricted export even without discretionary loads."""
    intervals = schedule_intervals(context, intent, minutes)
    for slot, _, _ in intervals:
        assert slot.pv_forecast_kw is not None and slot.baseline_load_forecast_kw is not None
        if slot.pv_forecast_kw - slot.baseline_load_forecast_kw > float(options[CONF_GRID_EXPORT_LIMIT_KW]):
            raise ScheduleError("grid_export_limit_exceeded")
    return intervals


def uncapped_block_safe(
    context: DecisionContext, options: dict[str, Any], start: datetime, end: datetime,
) -> bool:
    """Apply the same remaining forecast check to offers and retained periods."""
    intent = Intent("export_limit", "export", start, end, None, "disabled")
    try:
        uncapped_intervals(context, intent, int(options[CONF_PLANNING_INTERVAL_MINUTES]), options)
    except ScheduleError:
        return False
    return True


def _eligible_export_blocks(
    context: DecisionContext, options: dict[str, Any], blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Preserve a safe half-hour when its neighbour cannot share an uncapped window."""
    eligible = [
        block for block in blocks
        if uncapped_block_safe(context, options, block_time(block["start"]), block_time(block["end"]))
    ]
    return [{**blocks[0], "end": blocks[1]["end"]}] if len(eligible) == 2 else eligible


def _export_constraints(context: DecisionContext, options: dict[str, Any], owned_until: str | None) -> dict[str, Any]:
    """Offer feasible tariff windows with the required release gap."""
    hold = minimum_window(ActionAsset.ENPHASE_EXPORT_LIMIT, options)
    gap = timedelta(seconds=export_change_interval(options))
    earliest = context.created_at
    if owned_until:
        earliest = max(earliest, block_time(owned_until) + gap)
    confirmed = confirmed_export_setting(context)
    previous_end = None
    export_intervals = []
    blocks = context.export_limit.get("blocks", [])
    if not owned_until and adjacent_export_pair(blocks, earliest, hold):
        blocks = _eligible_export_blocks(context, options, blocks)
    for block in blocks:
        setting = "zero" if block["watts"] == 0 else "disabled"
        if previous_end is None and not owned_until and setting == confirmed:
            # Holding a confirmed setting needs no command or release gap.
            continue
        available_from = max(block_time(block["start"]), earliest)
        end = block_time(block["end"])
        # Offer adjacent blocks as a usable pair when both holds fit.
        # Otherwise keep the second block available as an alternative.
        if previous_end is not None and end - previous_end >= gap + hold:
            available_from = max(available_from, previous_end + gap)
        if end - available_from >= hold:
            export_intervals.append([available_from.isoformat(), end.isoformat(), setting])
            previous_end = end
    return {
        "export_confirmed_setting": confirmed, "export_intervals": export_intervals,
        "export_min_hold_seconds": hold.total_seconds(), "export_min_gap_seconds": gap.total_seconds(),
    }


def _preparation_evidence(
    context: DecisionContext, options: dict[str, Any], targets: dict[str, str],
) -> dict[str, Any]:
    """Keep room keys local until all timing and comparison data have been aligned."""
    supported = supported_targets(context)
    peak = price_window(context, options)
    deadline = (context.slots[peak.peak_start].valid_at - context.created_at).total_seconds() / 60 if peak else None
    rooms = temperatures(context)
    learned = {}
    examples = {}
    for mode in ("heat", "cool"):
        if mode not in targets:
            continue
        power = _number(qualified_active_power(context.climate_engine, mode))
        ordered = supported if mode == "cool" else supported[::-1]
        deep = ordered[0] if ordered else None
        prediction = target_timing(context, options, mode, deep, deadline)
        zones = {}
        for zone, row in prediction["zones"].items():
            low, high = bounds(context, rooms.get(zone, {}))
            zones[zone] = RoomPrediction(
                low_c=_number(low), high_c=_number(high),
                temperature=_number(row.get("temperature")),
                target=_number(row.get("target")),
                rate_c_per_hour=_number(row.get("rate_c_per_hour")),
                passive_drift_c_per_hour=_number(row.get("passive_drift_c_per_hour")),
                required_minutes=_number(row.get("required_minutes")),
            )
        examples[mode] = (compare_and_adjust_timing(context, options, mode, ordered, peak, zones)
                          if power is not None else None)
        learned[mode] = {"mean_active_kw": power, "zones": list(zones.values())}
    return {"supported_targets_c": supported, "learned": learned, "preconditioning": examples}


def instructions(context: DecisionContext, options: dict[str, Any], targets: dict[str, str]) -> str:
    """Build a purpose-limited snapshot with no Home Assistant identifiers."""
    return _schedule_request(context, options, targets)[0]


def _schedule_request(
    context: DecisionContext, options: dict[str, Any], targets: dict[str, str],
) -> tuple[str, set[tuple[datetime, datetime, str]]]:
    """Keep the exact offered export intervals alongside the provider message."""
    interval = timedelta(minutes=int(options[CONF_PLANNING_INTERVAL_MINUTES]))
    series = [
        [
            slot.valid_at.isoformat(), (slot.end_at or slot.valid_at + interval).isoformat(),
            *map(_number, (
                slot.import_price, slot.export_price, slot.pv_forecast_kw, slot.pv_forecast_lower_kw,
                slot.baseline_load_forecast_kw, slot.baseline_load_forecast_upper_kw,
                slot.outdoor_temperature_forecast_c, slot.carbon_intensity_g_per_kwh,
            )),
        ]
        for slot in context.slots
    ]
    data: dict[str, Any] = {
        "now": context.created_at.isoformat(),
        "allowed_operations": targets,
        "live_kw": {key: _number(context.ai_power_kw.get(key)) for key in (
            "household", "solar", "grid", "battery",
        )},
        "continuity": {
            "previous_windows": context.ai_previous_windows,
            "last_rejection": context.ai_last_rejection,
            "recent_results": context.ai_results,
        },
        "forecast_quality": {
            "overall_confidence": _number(context.forecast_confidence),
            "solar_confidence": _number(context.forecast_confidence_by_source.get(CONF_PV_FORECAST)),
            "load_confidence": _number(context.forecast_confidence_by_source.get(CONF_HOUSEHOLD_LOAD)),
            "solar_holdout_mape_percent": _number(context.ai_forecast_errors.get("solar_holdout_mape_percent")),
            "load_validation_mae_kw": _number(context.ai_forecast_errors.get("load_validation_mae_kw")),
        },
        "slot_fields": [
            "start", "end", "import_price", "export_price", "solar_kw", "solar_lower_kw",
            "load_kw", "load_upper_kw", "outdoor_c", "carbon_g_per_kwh",
        ],
        "forecast": series,
        "priorities": [
            key for key in str(options.get(CONF_PRIORITY_WEIGHTS, "")).split(",")
            if key in {"cost", "comfort", "ev_readiness", "battery_reserve", "solar_self_consumption", "carbon"}
        ],
        "site": {
            "battery_soc_percent": _number(context.current_battery_soc_percent),
            "battery_floor_percent": _number(options.get(CONF_BATTERY_MIN_SOC_PERCENT)),
            "import_limit_kw": _number(
                context.ev_evidence.get("ai_grid_limit_kw", options.get(CONF_GRID_IMPORT_LIMIT_KW))
            ),
            "export_limit_kw": _number(options.get(CONF_GRID_EXPORT_LIMIT_KW)),
            "other_committed_ev_kw": _number(context.ev_evidence.get("ai_other_ev_kw")),
            "local_committed_ev_kw": _number(context.ev_evidence.get("ai_reserved_ev_kw")),
        },
        "owned_until": context.ev_evidence.get("ai_owned_until", {}),
    }
    if "cfg" in battery_policy.strategies(options, execute=False):
        data["battery_import"] = {
            "advisory_only": True, "rule": "Local optimisation reserves grid capacity. Never command battery trades.",
        }
    if "dtg" in battery_policy.strategies(options, execute=False):
        data["battery_export"] = {
            "advisory_only": True, "wear_per_delivered_kwh": options[CONF_BATTERY_WEAR_COST],
            "rule": "Consider future feed-in value and replacement cost. Never schedule or assume battery export.",
        }
    if "battery_profile" in targets or "battery_export" in data or "battery_import" in data:
        profile = context.current_enphase_profile
        data["battery"] = {
            "profile": "self_consumption" if profile and profile == context.enphase_self_consumption_profile
            else "full_backup" if profile and profile == context.enphase_full_backup_profile else "vendor_control",
            "usable_capacity_kwh": _number(options.get(CONF_BATTERY_USABLE_CAPACITY_KWH)),
            "max_charge_kw": _number(options.get(CONF_BATTERY_MAX_CHARGE_KW)),
            "max_discharge_kw": _number(options.get(CONF_BATTERY_MAX_DISCHARGE_KW)),
            "round_trip_efficiency_percent": _number(options.get(CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT)),
            "min_hold_minutes": _number(options.get(CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES)),
        }
    if "vehicle" in targets.values():
        ready_by = _next_ready_by(
            context.created_at, context.ev_ready_by or str(options[CONF_DEFAULT_READY_BY]), context.local_timezone,
        )
        data["ev"] = {
            "soc_percent": _number(context.current_ev_soc_percent),
            "target_percent": _number(context.ev_target_soc_percent),
            "ready_by": ready_by.isoformat(),
            "earliest_start": _ev_earliest_start(
                context.created_at, ready_by, str(options[CONF_EV_EARLIEST_START]), context.local_timezone,
            ).isoformat(),
            "charging": context.ev_charging is True,
            "power_kw": _number(ev_power_kw(context, options)),
            "soc_percent_per_kwh": _number(
                context.ev_evidence.get("ai_soc_per_kwh", options[CONF_EV_SOC_PER_KWH])
            ),
            "min_dwell_minutes": minimum_window(ActionAsset.EV, options).total_seconds() / 60,
            "readiness_buffer_minutes": _number(options.get("ev_readiness_buffer_minutes", 30)),
            "max_import_price": _number(options[CONF_EV_MAX_IMPORT_PRICE])
            if options[CONF_EV_PRICE_LIMIT_ENABLED] else None,
            "emergency_price": _number(options.get("ev_emergency_price"))
            if options.get("ev_price_policy") == "departure_priority" else None,
        }
    green_rules = ""
    if GREEN_OPERATION in targets:
        capacities = green_capacities(context, options) if series else []
        held = instant(context.ev_evidence.get("green_hold_until")) or context.created_at
        owned = instant(data["owned_until"].get("vehicle"))
        if owned:
            held = max(held, owned + minimum_window(ActionAsset.EV, options))
        capacities = [
            0.0 if max(context.created_at, slot.valid_at) < held else capacity
            for slot, capacity in zip(context.slots, capacities, strict=True)
        ]
        data["slot_fields"].append("green_feasible_kw")
        for row, capacity in zip(series, capacities, strict=True):
            row.append(capacity)
        data["ev"]["green"] = {
            "priority": options["green_priority"], "current_feasible_kw": next(iter(capacities), 0),
            "minimum_minutes": green_window(options, restarting=bool(context.ev_charging)).total_seconds() / 60,
            "hold_until": context.ev_evidence.get("green_hold_until"),
            "remaining_adjustments": context.ev_evidence["green_remaining"],
        }
        green_rules = (
            "Use green_charge_ev for forecast solar surplus after home loads and battery priority. "
            "Choose windows with positive green_feasible_kw and at least green.minimum_minutes remaining "
            "at dispatch. Allow time for the reply. Start neither EV operation before green.hold_until. "
            "Green charging ignores earliest_start and accepts a departure shortfall. "
            "Leave amps to local control. Do not use grid top-ups in Green mode. "
        )
    zone_rules = ""
    climate_offered = bool({"heat", "cool"} & targets.keys())
    if climate_offered or (options.get(CONF_CLIMATE_CONTROL_ENABLED) is True
                           and context.climate_inputs.get("power_source_type") == "estimated"):
        data["zone_limits"] = {
            "individual_control": False,
            "climate_offered": climate_offered,
            "thermostat_enabled": [
                enabled is True for enabled in context.climate_inputs.get("thermostat_enabled", ())
            ],
        }
        zone_rules = (
            "Zone control is local only. Never request zone changes or assume disabled or unknown zones can run. "
            "Use only listed whole-system climate operations. If climate_offered is false, leave any "
            "preconditioning to the local controller. "
        )
    if climate_offered:
        mode = context.current_hvac_mode
        source = context.climate_inputs.get("power_source_type")
        data["climate"] = {
            "mode": mode if mode in ("off", "heat", "cool", "auto", "heat_cool", "fan_only", "dry") else None,
            "power_source": source if source in ("measured", "estimated") else "unknown",
            "live_kw": _number(context.ai_power_kw.get("hvac")),
            "last_preparation": last_preparation(context),
            "load_excludes_hvac": context.climate_inputs.get("load_excludes_hvac") is True,
            **_preparation_evidence(context, options, targets),
            "occupied_comfort_applies": context.occupancy_state == OccupancyState.OCCUPIED,
            "preconditioning_allowed_while_away": options.get(CONF_HVAC_PRECONDITION_WHILE_AWAY) is True,
            "min_c": _number(context.occupied_temperature_low_c),
            "max_c": _number(context.occupied_temperature_high_c),
            "head_temperature_c": _number(context.current_hvac_temperature_c),
            "maximum_minutes": options[CONF_HVAC_PRECONDITION_MAX_LEAD_MINUTES],
            "minimum_saving": _number(options[CONF_HVAC_MIN_SAVING]),
            "min_cycle_minutes": _number(options.get(CONF_HVAC_MIN_CYCLE_MINUTES)),
            "zone_temperatures_c": [_number(room.get("temperature")) for room in temperatures(context).values()],
        }
    export_rules = ""
    if "export_limit" in targets:
        data.update(_export_constraints(context, options, data["owned_until"].get("export")))
        export_rules = (
            "For each export action copy the exact start, end and setting from one listed export interval. "
            "Never shorten or merge intervals. Each must last at least export_min_hold_seconds. "
            "Leave at least export_min_gap_seconds between "
            "the end of one export action and the start of the next. Choose only one if both cannot fit. "
            "Omit export actions if export_intervals is empty or no change is needed. "
        )
    message = (
        "Create one joint energy plan in version 1. Use only listed operation and target pairs. "
        + (OBJECTIVE if "climate" in data else "")
        + "Follow priorities in order. For cost, minimize total net electricity cost over the horizon: "
        "sum imported kWh times import_price minus exported kWh times export_price for each interval. "
        "Respect negative prices, lost export revenue, battery losses, reserve, comfort and EV deadlines. "
        "Use lower solar and upper load to check feasibility under uncertainty. "
        "Live kW is a snapshot, not extra forecast demand. Positive grid means import, positive battery "
        "means discharge. Null means unknown. "
        "Previous windows are advisory, not proof of execution. Recheck current evidence, avoid rejected "
        "choices and unnecessary switching, and respect owned_until. Return a complete replacement plan. "
        "Use the supplied absolute times with UTC offsets. The end is when control is released. "
        "Allow the minimum dwell both during each action and between actions on the same target. "
        "A target listed in owned_until is already controlled. Leave it alone until its release time "
        "plus its minimum dwell. Do not repeat its existing action. "
        "Include temperature_c only for heat or cool. Include setting only for battery_profile "
        "(arbitrage) or export_limit (zero or disabled). "
        f"{zone_rules}{export_rules}{green_rules}"
        "Reserve no_opportunity for no_action. "
        "Use no_action and an empty actions array if a supported safe schedule cannot be proposed. "
        "Respect site limits and do not assume missing evidence. Return only structured data.\n"
        + json.dumps(data, allow_nan=False, separators=(",", ":"))
    )
    if len(message.encode()) > MAX_REQUEST_BYTES:
        raise ScheduleError("ai_request_too_large")
    return message, {(_instant(start), _instant(end), setting)
                     for start, end, setting in data.get("export_intervals", [])}


def provider_available(hass: HomeAssistant, provider: str) -> bool:
    """Require a mapped AI Task entity and its registered data capability."""
    return (
        provider.startswith("ai_task.")
        and hass.services.has_service("ai_task", "generate_data")
        and (state := hass.states.get(provider)) is not None
        and state.state != "unavailable"
    )


async def async_request_schedule(
    hass: HomeAssistant, provider: str, context: DecisionContext,
    options: dict[str, Any], targets: dict[str, str], end: datetime,
    deadline: float | None = None, current: Callable[[], bool] | None = None,
) -> Schedule:
    """Request a bounded response from the explicitly selected AI Task."""
    if not provider_available(hass, provider):
        raise ScheduleError("ai_provider_unavailable")
    loop = asyncio.get_running_loop()
    if deadline is None:
        deadline = loop.time() + int(options[CONF_AI_TIMEOUT_SECONDS])
    try:
        async with asyncio.timeout_at(deadline) as timeout:
            message, offered = (
                await hass.async_add_executor_job(_schedule_request, context, options, targets)
                if {"heat", "cool"} & targets.keys() else _schedule_request(context, options, targets)
            )
            structure = probatio.Schema({
                probatio.Required(field): selector(details["selector"])
                for field, details in schedule_structure().items()
            }, extra=probatio.PREVENT_EXTRA)
            # A service call would put the raw prompt on the Recorder event bus.
            ai_task = import_module("homeassistant.components.ai_task")
            if timeout.expired() or loop.time() >= deadline:
                raise TimeoutError
            if (current is not None and not current()) or not provider_available(hass, provider):
                raise ScheduleError("ai_provider_unavailable")
            result = await ai_task.async_generate_data(
                hass, entity_id=provider, task_name="Energy Planner schedule", instructions=message,
                structure=structure,
            )
    except ScheduleError:
        raise
    except TimeoutError as err:
        raise ScheduleError("ai_timeout") from err
    except Exception as err:
        raise ScheduleError("ai_provider_failed") from err
    if timeout.expired() or loop.time() >= deadline:
        raise ScheduleError("ai_timeout")
    try:
        schedule = decode_schedule(
            result.as_dict(), targets=targets, start=context.created_at.replace(microsecond=0), end=end,
        )
        for action in schedule.actions:
            if action.operation == "export_limit" and (action.start, action.end, action.setting) not in offered:
                raise ScheduleError("ai_export_tariff_mismatch")
        return schedule
    except ScheduleError as error:
        raise InvalidScheduleReply(str(error)) from error
