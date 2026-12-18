"""Durable local closeout of device control acquired by an AI schedule."""

from __future__ import annotations

import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from .adapter_helpers import profile_control_service
from .climate_inputs import instant
from .const import (
    AI_CONTINUATION,
    AI_END,
    AI_ESTIMATED_PRECONDITIONING,
    AI_WINDOW,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES,
    CONF_HVAC_MIN_CYCLE_MINUTES,
    CONF_HVAC_PRECONDITION_WHILE_AWAY,
    CONF_PLANNING_INTERVAL_MINUTES,
    DEFAULT_OPTIONS,
)
from .ev_modes import GREEN, green_window
from .ev_policy import ev_dwell
from .export_limit_cooldown import MIN_CHANGE_SECONDS
from .export_limit_cooldown import interval as export_change_interval
from .export_limit_policy import READBACK_MAX_AGE, allows_uncapped_export, tariff_window
from .forecasts import import_interval_status
from .hvac_direction import mode_allowed
from .models import ActionAsset, ActionKind, DecisionContext, InputHealth, OccupancyState, PlanAction
from .planner_hvac import HVACPlanningPolicy
from .planning_grid import slots_from
from .safety import forced
from .zone_temperature import comfort_breached, feedback_missing

if TYPE_CHECKING:
    from .executor import Executor

_LOGGER = logging.getLogger(__name__)
_ENDS = "ai_control_ends"
_OWNER_KEYS = {
    ActionAsset.EV: ("ev_smart_charging_state", "ev_smart_charging_command_entity_id"),
    ActionAsset.DAIKIN: ("hvac_control", "climate_automations"),
    ActionAsset.ENPHASE: ("enphase_profile", "enphase_profile_changed_at"),
    ActionAsset.ENPHASE_EXPORT_LIMIT: ("enphase_export_limit",),
}
_TARGETS: dict[str, str] = {
    ActionAsset.EV: "vehicle", ActionAsset.DAIKIN: "climate",
    ActionAsset.ENPHASE: "battery", ActionAsset.ENPHASE_EXPORT_LIMIT: "export",
}


def _records(ownership: dict[str, Any]) -> dict[str, Any]:
    value = ownership.get(_ENDS)
    return dict(value) if isinstance(value, dict) else {}


def active_ends(ownership: dict[str, Any]) -> dict[str, datetime]:
    """Read persisted deadlines without binding them to the provider lifecycle."""
    records = _records(ownership)
    return {
        _TARGETS[asset]: deadline for asset in _TARGETS
        if isinstance(record := records.get(asset), dict)
        and (deadline := instant(record.get("end"))) is not None
    }


def control_windows(ownership: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Capture the durable, local agreements needed to validate replacements."""
    return {_TARGETS[asset]: dict(record) for asset, record in _records(ownership).items()
            if asset in _TARGETS and isinstance(record, dict)}


def local_tariff_window(record: dict[str, Any]) -> bool:
    """Only local preparation reserves an estimated load in its durable window."""
    return "estimated_hvac_kw" in record


def control_signature(action: PlanAction) -> dict[str, Any]:
    """Identify the exact device settings a continuation may keep."""
    desired = action.desired_state
    if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return dict(tariff_window(desired))
    fields = {
        ActionAsset.EV: ("target_soc_percent", "projected_load_kw_now", "power_limit", "ai_vehicle_session"),
        ActionAsset.DAIKIN: ("hvac_mode", "target_temperature", "controlled_zones", "configured_zones_only"),
        ActionAsset.ENPHASE: ("profile",),
    }
    signature = {key: desired.get(key) for key in fields[action.asset]}
    if action.asset == ActionAsset.EV and desired.get("vehicle_mode") == GREEN:
        signature["vehicle_mode"] = GREEN
    if action.asset == ActionAsset.DAIKIN and isinstance(zones := desired.get("zone_intent"), dict):
        signature["zones"] = {key: zones.get(key) for key in ("pairs", "power", "targets")}
    return signature


def has_end(ownership: dict[str, Any], asset: ActionAsset) -> bool:
    """Return whether this asset has an outstanding durable end."""
    return asset in _records(ownership)


def _owned(ownership: dict[str, Any], asset: str) -> bool:
    if asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        state = ownership.get(asset)
        return isinstance(state, dict) and any(state.get(key) for key in ("baseline", "pending", "restoring"))
    return any(ownership.get(key) for key in _OWNER_KEYS[ActionAsset(asset)])


def minimum_window(asset: ActionAsset, options: dict[str, Any]) -> timedelta:
    """Return the minimum remaining operating time at acquisition."""
    if asset == ActionAsset.EV:
        return ev_dwell(options)
    if asset == ActionAsset.ENPHASE and forced(options, asset):
        return timedelta(0)
    return configured_window(asset, options)


def configured_window(asset: ActionAsset, options: dict[str, Any]) -> timedelta:
    """Return the operating window without scheduling exceptions."""
    if asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return max(
            timedelta(seconds=export_change_interval(options)),
            timedelta(seconds=MIN_CHANGE_SECONDS) + READBACK_MAX_AGE,
        )
    minutes = {
        ActionAsset.DAIKIN: (CONF_HVAC_MIN_CYCLE_MINUTES, 20),
        ActionAsset.ENPHASE: (
            CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES, DEFAULT_OPTIONS[CONF_ENPHASE_PROFILE_MIN_HOLD_MINUTES],
        ),
    }.get(asset)
    assert minutes is not None
    return timedelta(minutes=float(options.get(*minutes)))


def acquisition_rejection(action: PlanAction, now: datetime, options: dict[str, Any]) -> str | None:
    """Preserve device dwell when the declared fixed end approaches."""
    desired = action.desired_state
    if AI_END not in desired:
        changing = bool(desired.get("green_adjustment"))
        if (desired.get("vehicle_mode") == GREEN and not desired.get("keep_charger_on")
                and (changing or not desired.get("charging_observed"))
                and (end := instant(desired.get("allocation_run_end"))) is not None
                and end != instant(desired.get("optimization", {}).get("estimated_completion"))
                and end - now < green_window(options, restarting=changing)):
            return "ev_allocation_expired"
        return None
    duration = minimum_window(action.asset, options)
    if desired.get("vehicle_mode") == GREEN:
        duration = green_window(options, restarting=bool(desired.get("green_adjustment")))
    if (end := instant(desired[AI_END])) is None or end - now < duration:
        return "ai_action_dwell"
    return None


def enphase_end_record(ownership: dict[str, Any]) -> dict[str, Any] | None:
    """Return the profile and entity bound to an AI acquisition."""
    record = _records(ownership).get(ActionAsset.ENPHASE)
    return record if isinstance(record, dict) and "entity_id" in record else None


async def async_reserve_end(
    executor: Executor, action: PlanAction, now: datetime, *, retry: bool = False,
) -> bool:
    """Acknowledge the local end before a command can acquire ownership."""
    ownership = dict(executor.store.data.get("ownership", {}))
    records = _records(ownership)
    existing = records.get(action.asset)
    # Stops and explicit existing restoration paths keep their own authority.
    if (action.kind in {ActionKind.EV_STOP, ActionKind.RELEASE_HVAC, ActionKind.RESTORE_AI,
                        ActionKind.RESTORE_EXPORT_LIMIT}
            or action.desired_state.get("charging_required_now") is False):
        return True
    if AI_END not in action.desired_state:
        return existing is None
    if (end := instant(action.desired_state.get(AI_END))) is None or end <= now:
        return False
    record = {
        "start": action.desired_state[AI_WINDOW], "end": end.isoformat(),
        "intent": control_signature(action),
    }
    if action.asset == ActionAsset.DAIKIN and action.desired_state.get(AI_ESTIMATED_PRECONDITIONING):
        record["estimated_hvac_kw"] = action.desired_state["projected_hvac_load_kw"]
    if action.asset == ActionAsset.ENPHASE and isinstance(profile := action.desired_state.get("profile"), str):
        entity_id = executor.entry_data.get(CONF_ENPHASE_PROFILE)
        record.update(profile=profile, entity_id=entity_id,
                      service=profile_control_service(executor.entry_data, entity_id))
    if (action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT
            and isinstance(block := action.desired_state.get("tariff_block"), dict)):
        record["tariff_block"] = block
    if existing is not None:
        return retry and isinstance(existing, dict) and all(existing.get(key) == value for key, value in record.items())
    records[str(action.asset)] = {**record, "reserved_at": now.isoformat()}
    ownership[_ENDS] = records
    await executor.store.async_save_ownership(ownership)
    await executor.store.async_flush()
    return True


async def async_continue_end(
    executor: Executor, action: PlanAction, *, now: Callable[[], datetime], current: Callable[[], bool],
) -> bool:
    """Extend confirmed ownership without issuing a replacement device command."""
    original = executor.store.data.get("ownership", {})
    records = _records(original)
    record = records.get(action.asset)
    prior = instant(action.desired_state.get(AI_CONTINUATION))
    end = instant(action.desired_state.get(AI_END))
    if (not isinstance(record, dict) or prior is None or end is None or end < prior
            or action.desired_state.get("vehicle_mode") == GREEN
            or record.get("end") != prior.isoformat() or record.get("intent") != control_signature(action)
            or not _owned(original, action.asset)):
        return False

    def can_extend() -> bool:
        at = now()
        return (at < prior and current() and executor.store.data.get("ownership") is original
                and executor.ai_continuation_verified(action, original, record, at))

    if not can_extend():
        return False
    if end == prior:
        return True
    updated = {**record, "end": end.isoformat()}
    ownership = {**original, _ENDS: {**records, str(action.asset): updated}}
    return await executor.store.async_publish_control_update(
        lambda: {"ownership": ownership}, can_extend, require_durable=True,
    )


async def async_confirm_enphase_end(executor: Executor, action: PlanAction, reserved_at: datetime) -> None:
    """Distinguish confirmed profile ownership from an interrupted write."""
    if AI_END not in action.desired_state:
        return
    ownership = dict(executor.store.data.get("ownership", {}))
    records = _records(ownership)
    record = records.get(ActionAsset.ENPHASE)
    if isinstance(record, dict) and record.get("reserved_at") == reserved_at.isoformat():
        records[ActionAsset.ENPHASE] = {**record, "confirmed": True}
        ownership[_ENDS] = records
        await executor.store.async_save_ownership(ownership)
        await executor.store.async_flush()


async def async_discard_unsent_end(executor: Executor, action: PlanAction, reserved_at: datetime) -> None:
    """Remove only this attempt's lease when dispatch was disproved."""
    ownership = dict(executor.store.data.get("ownership", {}))
    record = _records(ownership).get(action.asset)
    if (AI_END in action.desired_state and isinstance(record, dict)
            and record.get("reserved_at") == reserved_at.isoformat()
            and record.get("start") == action.desired_state.get(AI_WINDOW)):
        await _async_remove_end(executor, str(action.asset), record)


async def async_schedule_inherited_release(executor: Executor, now: datetime) -> None:
    """Record deterministic ownership for local cleanup after the mode changes."""
    ownership = dict(executor.store.data.get("ownership", {}))
    records = _records(ownership)
    inherited = {
        asset: {"end": now.isoformat(), "reserved_at": now.isoformat()}
        for asset in _OWNER_KEYS if asset not in records and _owned(ownership, asset)
    }
    if inherited:
        ownership[_ENDS] = {**records, **inherited}
        await executor.store.async_save_ownership(ownership)
        await executor.store.async_flush()


async def async_release_vehicle_window(executor: Executor, now: datetime) -> None:
    """Expire only the vehicle agreement when an operator changes its mode."""
    ownership = dict(executor.store.data.get("ownership", {}))
    records = _records(ownership)
    record = records.get(ActionAsset.EV)
    if not isinstance(record, dict):
        return
    due = {**record, "end": now.isoformat()}
    ownership[_ENDS] = {**records, str(ActionAsset.EV): due}
    await executor.store.async_save_ownership(ownership)
    await executor.store.async_flush()
    await _async_finish_end(executor, now, None, ActionAsset.EV, due)


class _PriceSuccessor(NamedTuple):
    check_at: datetime
    price: float


def _price_successor(
    context: DecisionContext, end: datetime, now: datetime, minutes: int,
) -> _PriceSuccessor | None:
    """Use one unambiguous successor for both the timer and the price check."""
    matches = [row for row in context.climate_inputs.get("tariff_intervals", ()) if instant(row["start"]) == end]
    if len(matches) != 1 or now - end >= timedelta(minutes=minutes):
        return None
    until = instant(matches[0]["end"])
    if until is None or until <= now:
        return None
    return _PriceSuccessor(end + min(until - end, timedelta(minutes=minutes)), matches[0]["price"])


def next_local_tariff_check(context: DecisionContext, now: datetime, minutes: int) -> datetime | None:
    """Wake at expiry, then at the earlier of successor end and the grace limit."""
    _, end = import_interval_status(context.climate_inputs.get("import_interval", {}), now, None)
    if end is None or now < end:
        return end
    successor = _price_successor(context, end, now, minutes)
    return successor.check_at if successor else None


def _owned_price_context(
    context: DecisionContext, now: datetime, options: dict[str, Any],
) -> DecisionContext | None:
    """Align a late tariff update to the priced successor, even if planning crossed the boundary."""
    live = context.climate_inputs.get("import_interval", {})
    price = context.slots[0].import_price if context.slots else None
    valid, end = import_interval_status(live, now, price)
    if valid:
        return context
    minutes = int(options[CONF_PLANNING_INTERVAL_MINUTES])
    if end is None or now < end or not (successor := _price_successor(context, end, now, minutes)):
        return None
    slots = slots_from(context.slots, now, minutes)
    if slots and end <= slots[0].valid_at and successor.price == slots[0].import_price:
        return replace(context, created_at=now, slots=slots)
    return None


def _still_preparing(context: DecisionContext, options: dict[str, Any], record: dict[str, Any]) -> bool:
    """Recheck tariff, room targets and overrides before retaining local control."""
    policy = HVACPlanningPolicy(options, context.climate_inputs.get("thermal_model", {}))
    return (
        context.hvac_control.get("phase") == "preconditioning"
        and policy.permits_estimated_preparation(context)
        and (action := policy.tariff_preparation(deepcopy(context), retaining=True)) is not None
        and not action.desired_state.get("zone_control_blocked")
        and control_signature(action) == record.get("intent")
    )


def _export_pair_valid(record: dict[str, Any], context: DecisionContext, options: dict[str, Any]) -> bool:
    """Retire combined authority if either remaining period no longer permits export."""
    intent = record.get("intent", {})
    window = tariff_window(intent if isinstance(intent, dict) else {})
    first = window["tariff_block"]
    if not isinstance(first, dict):
        return False
    if "next_tariff_block" not in window:
        deadline = instant(record.get("end"))
        return bool((end := instant(first.get("end"))) and deadline and end >= deadline)
    blocks = context.export_limit.get("blocks", [])
    second = window["next_tariff_block"]
    if (not isinstance(second, dict)
            or first.get("end") != second.get("start") or instant(second.get("end")) != instant(record.get("end"))):
        return False
    from .ai_schedule import uncapped_block_safe

    for expected in (first, second):
        start, end = instant(expected.get("start")), instant(expected.get("end"))
        if start is None or end is None or start >= end:
            return False
        if end <= context.created_at:
            continue
        if not any(
            block["start"] == expected["start"] and block["end"] == expected["end"]
            and allows_uncapped_export(block) for block in blocks
        ):
            return False
        if not uncapped_block_safe(context, options, start, end):
            return False
    return True


def _unsafe(
    asset: str, context: DecisionContext, options: dict[str, Any],
) -> bool:
    if asset == ActionAsset.DAIKIN:
        mode = context.hvac_control.get("mode")
        return (
            context.input_health not in {InputHealth.HEALTHY, InputHealth.DEGRADED}
            or bool(context.hvac_control.get("required_evidence_lost"))
            or context.occupancy_state == OccupancyState.UNKNOWN
            or (context.occupancy_state == OccupancyState.AWAY and not options.get(CONF_HVAC_PRECONDITION_WHILE_AWAY))
            or feedback_missing(context)
            or (mode in {"heat", "cool"} and (
                not mode_allowed(options, mode) or comfort_breached(context, mode, coasting=False)
            ))
        )
    if asset == ActionAsset.ENPHASE:
        return (
            context.current_battery_soc_percent is None
            or context.current_battery_soc_percent < float(options[CONF_BATTERY_MIN_SOC_PERCENT])
        )
    if asset == ActionAsset.EV:
        return not ev_load_evidence_usable(context) or (
            context.current_ev_soc_percent is not None and context.ev_target_soc_percent is not None
            and context.current_ev_soc_percent >= context.ev_target_soc_percent
        )
    return False


def ev_load_evidence_usable(context: DecisionContext) -> bool:
    """AI EV windows require normal consumption evidence for their full planned load."""
    fallback = context.ev_evidence.get("load_fallback", {})
    return not (fallback.get("fallback_applied") or fallback.get("recovery_pending"))


async def async_finish_ends(
    executor: Executor, now: datetime, context: DecisionContext | None = None, *, due_only: bool = False,
) -> None:
    """Release one area at a time without relying on a new AI response."""
    ownership = dict(executor.store.data.get("ownership", {}))
    for asset, record in _records(ownership).items():
        if asset not in _OWNER_KEYS or not isinstance(record, dict):
            continue
        # A deadline timer has the previous snapshot. The fresh planning
        # pass checks eligibility for windows that are still running.
        if due_only and (end := instant(record.get("end"))) is not None and end > now:
            continue
        try:
            await _async_finish_end(executor, now, context, asset, record)
        except Exception as error:  # noqa: BLE001 - a failing asset cannot strand other owned equipment.
            _LOGGER.warning("AI control release failed for %s (%s)", asset, type(error).__name__)


async def _async_finish_end(
    executor: Executor, now: datetime, context: DecisionContext | None, asset: str, record: dict[str, Any],
) -> None:
    deadline = instant(record.get("end"))
    reserved_at = instant(record.get("reserved_at"))
    owned = _owned(executor.store.data.get("ownership", {}), asset)
    manual_ev = context is not None and asset == ActionAsset.EV and any(
        override.kind == "manual_ev_charging" and override.reason in {"manual_start", "charge_now"}
        and (override.expires_at is None or now < override.expires_at) for override in context.active_overrides
    )
    # A provider window allows one fixed current. Release it on a sustained
    # shortfall after the hold so only a newly approved window can restart it.
    green_shortfall = (
        context is not None and asset == ActionAsset.EV and context.ev_charging
        and (record.get("intent") or {}).get("vehicle_mode") == GREEN
        and context.ev_evidence.get("green_deficit_kw")
        and not context.ev_evidence.get("external_hold")
        and (instant(context.ev_evidence.get("green_hold_until")) or now) <= now
    )
    price_pending = False
    if context is not None and local_tariff_window(record) and deadline is not None and deadline > now:
        context = _owned_price_context(context, now, executor.options)
        price_pending = context is None
    if (owned and not manual_ev and not green_shortfall and not price_pending
            and deadline is not None and deadline > now
            and (reserved_at is None or reserved_at <= now)
            and (context is None or not _unsafe(asset, context, executor.options))
            and (context is None or asset != ActionAsset.ENPHASE_EXPORT_LIMIT
                 or _export_pair_valid(record, context, executor.options))
            and (context is None or not local_tariff_window(record)
                 or _still_preparing(context, executor.options, record))):
        return
    if owned and not manual_ev:
        reason = "import_interval_pending" if price_pending else "ai_control_window_ended"
        await executor.async_restore_device_control(asset, reason)
    if manual_ev or not _owned(executor.store.data.get("ownership", {}), asset):
        await _async_remove_end(executor, asset, record)


async def _async_remove_end(executor: Executor, asset: str, record: dict[str, Any]) -> None:
    ownership = dict(executor.store.data.get("ownership", {}))
    records = _records(ownership)
    if records.get(asset) != record:
        return
    records.pop(asset, None)
    if records:
        ownership[_ENDS] = records
    else:
        ownership.pop(_ENDS, None)
    await executor.store.async_save_ownership(ownership)
    await executor.store.async_flush()
