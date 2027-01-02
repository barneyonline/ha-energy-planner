"""Track vehicle charging preferences and current holds."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .const import (
    CONF_BATTERY_NET_POWER,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_GRID_NET_POWER,
    CONF_HOUSEHOLD_LOAD,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PV_OBSERVED,
)
from .enphase_charger import charger_entities, compatible, supported_mode
from .enphase_export_limit import feedback as export_feedback
from .ev import ev_charging_state
from .ev_modes import AUTO, DEDICATED, GREEN, OFF, VEHICLE_MODES, decision_text, hold_duration
from .ev_policy import MANUAL_CURRENT_HOLD, finite
from .ev_runtime import timestamp
from .models import DecisionContext
from .safety import is_restored_state
from .storage import async_save_provisional_ev_setting
from .vehicles import state_value

_DEFICIT_THRESHOLD_KW = 0.1
_DEFICIT_DURATION = timedelta(minutes=1)


def below_target(hass: Any, data: Mapping[str, Any], context: DecisionContext | None) -> bool:
    """Recheck live SOC and target even when a small change did not cause replanning."""
    from .inputs import _percent_float_or_none

    soc_id = data.get(CONF_EV_SOC)
    target_id = data.get(CONF_EV_SMART_CHARGING_TARGET_SOC)
    soc = (
        _percent_float_or_none(state_value(hass, soc_id))
        if soc_id
        else getattr(context, "current_ev_soc_percent", None)
    )
    target = (
        _percent_float_or_none(state_value(hass, target_id))
        if target_id
        else getattr(context, "ev_target_soc_percent", None)
    )
    return bool(soc is not None and target is not None and 0 <= soc < target <= 100)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_baseline(saved: dict[str, Any]) -> bool:
    entities = saved.get("entities")
    return (
        supported_mode(saved.get("mode"))
        and _nonempty(saved.get("key"))
        and _nonempty(saved.get("option"))
        and isinstance(saved.get("confirmed"), bool)
        and isinstance(entities, dict)
        and {"mode_select", "mode_sensor"} <= entities.keys()
        and all(_nonempty(value) for value in entities.values())
    )


def selected_mode(data: Mapping[str, Any], key: str) -> str:
    """Use Automatic for new profiles unless prior preferences were unreadable."""
    modes = data.get("vehicle_modes", {})
    return str(modes.get(key, modes.get("*", AUTO)))


def normalize_vehicle_settings(data: dict[str, Any]) -> None:
    """Validate persisted preferences, restoration bindings and hold evidence independently."""
    for key in ("vehicle_modes", "ev_native_mode", "ev_native_superseded", "ev_green_runtime"):
        if key in data and not isinstance(data[key], dict):
            data.pop(key)
            if key == "vehicle_modes":
                data[key] = {"*": OFF}
            elif key in ("ev_native_mode", "ev_native_superseded"):
                data["ev_native_superseded"] = {"mode": "unknown"}
    if modes := data.get("vehicle_modes"):
        # A corrupt explicit preference must never become permission to start.
        data["vehicle_modes"] = {
            key: mode if mode in VEHICLE_MODES else OFF for key, mode in modes.items() if _nonempty(key)
        }
    if (saved := data.get("ev_native_mode")) and not _valid_baseline(saved):
        data.pop("ev_native_mode")
        data["ev_native_superseded"] = {"mode": "unknown"}
    if (superseded := data.get("ev_native_superseded")) and not _nonempty(superseded.get("mode")):
        data["ev_native_superseded"] = {"mode": "unknown"}
    if runtime := data.get("ev_green_runtime"):
        changes = runtime.get("changes")
        normalized: dict[str, Any] = {}
        amps = finite(runtime.get("amps"))
        if (
            amps is not None
            and amps > 0
            and amps.is_integer()
            and _nonempty(runtime.get("key"))
            and _nonempty(runtime.get("entity"))
            and timestamp(runtime.get("until")) is not None
            and isinstance(runtime.get("manual", False), bool)
        ):
            normalized = {key: runtime[key] for key in ("key", "entity", "until", "manual") if key in runtime}
            normalized["amps"] = amps
        if isinstance(changes, list):
            normalized["changes"] = [value for value in changes if timestamp(value) is not None]
        data["ev_green_runtime"] = normalized


async def capture_vehicle_mode(coordinator: Any, context: Any, manager: Any, data: dict[str, Any]) -> None:
    """Snapshot the driver preference, current hold and simultaneous meter evidence."""

    key = getattr(context, "ev_vehicle_id", None) or DEDICATED
    store = coordinator.store
    mode = selected_mode(store.data, key)
    entities = charger_entities(coordinator.hass, data)
    if not entities and mode == AUTO:
        return
    evidence = context.ev_evidence
    now = context.created_at
    runtime = store.data.get("ev_green_runtime", {})
    cap = evidence.get("power_capability")
    evidence["tracked_amps"] = bool(entities.get("update_status") and entities.get("session_amps"))
    supported = compatible(data, entities) and not store.data.get("ev_native_superseded")
    evidence.update(
        vehicle_mode=mode,
        green_supported=supported,
        has_battery=bool(data.get("battery_soc_entity")),
        green_other_kw=coordinator.executor.ai_grid_capacity()[1],
    )
    if not entities:
        evidence["power_capability"] = None
        evidence["power_limit_mapped"] = True
        return
    recent = _recent_changes(runtime, now)
    evidence["green_remaining"] = max(0, coordinator.options["green_daily_adjustments"] - len(recent))
    if runtime.get("key") == key and runtime.get("entity") == entities.get("ev_power_limit_entity"):
        if context.ev_connected is False:
            await clear_green_hold(store)
        elif cap and not getattr(coordinator.executor, "ev_start_limit_feedback", None):
            if cap.current != runtime["amps"]:
                runtime = {
                    **runtime,
                    "amps": cap.current,
                    "manual": True,
                    "until": (now + MANUAL_CURRENT_HOLD).isoformat(),
                }
                await store.async_save_ev_setting("ev_green_runtime", runtime)
            if (timestamp(runtime["until"]) or now) > now:
                evidence.update(green_hold_until=runtime["until"], external_hold=runtime.get("manual", False))
                if not runtime.get("manual") and context.ev_charging is False:
                    # A refresh while off must not renew the restart allowance.
                    feedback = coordinator.hass.states.get(data["ev_charging_entity"])
                    if (
                        feedback
                        and not is_restored_state(feedback)
                        and ev_charging_state(feedback.state) is False
                        and (paused := timestamp(feedback.last_changed)) is not None
                        and paused <= now
                    ):
                        evidence["green_paused_at"] = paused.isoformat()
    # A driver can enable zero export while Planner has no gateway write authority.
    if not getattr(context, "export_limit", None) and (entity := data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)):
        observed, issue = export_feedback(coordinator.hass, entity, now)
        evidence["green_export_feedback"] = {
            "feedback_ready": issue is None,
            "feedback": {"watts": observed.get("watts"), "pending": observed.get("pending")},
        }
    evidence.pop("green_net_solar_kw", None)
    evidence.pop("green_shared_solar_kw", None)
    power = manager.ai_power_snapshot(now)
    samples = {
        entity: MeterSample(manager.sampled_power_at(entity), power.get(reading))
        for source, reading in ((CONF_GRID_NET_POWER, "grid"), (CONF_BATTERY_NET_POWER, "battery"))
        if (entity := data.get(source))
    }
    # Combining earlier export with later EV draw can count the same power twice.
    pair = _meter_pair(samples)
    coherent = pair is not None and pair.synchronized
    if pair and coherent and power.get("household") is not None:
        coherent = pair.latest == manager.sampled_power_at(data.get(CONF_HOUSEHOLD_LOAD))
    evidence.update(green_grid_kw=power.get("grid") if coherent else None, green_battery_kw=power.get("battery"))
    # Automatic can also own a provider-selected Green charging session.
    # Release clears the current hold. While idle, the tracker only continues
    # established readings for this same vehicle and never starts a new run.
    green_session = mode == GREEN or (mode == AUTO and (runtime.get("key") == key or not context.ev_charging))
    if green_session and context.ev_connected and not evidence.get("external_hold"):
        coordinator._green_deficits, deficit = _observe_deficit(
            getattr(coordinator, "_green_deficits", {}),
            key,
            samples,
            int(coordinator.options.get(CONF_PLANNING_INTERVAL_MINUTES, 5)),
            bool(context.ev_charging),
        )
        if deficit:
            evidence["green_deficit_kw"] = deficit
    else:
        coordinator._green_deficits = {}
    if (gross := power.get("household")) is not None:
        vehicle = manager.sampled_ev_power_with_load(now)
        evidence.update(ai_load_at_capture_kw=gross, ai_ev_at_capture_kw=vehicle)
        hvac = power.get("hvac") or 0.0
        included = vehicle if vehicle is not None and 0 <= vehicle <= gross - hvac else 0.0
        evidence["green_included_kw"] = included
        if power["solar"] is not None:
            evidence["live_surplus_kw"] = max(0.0, power["solar"] - gross + included)
            # Count only export backed by solar from the same site snapshot.
            # Subtract charging from PV headroom and discharge from grid
            # export. The smaller estimate wins if the meters disagree.
            if pair and coherent and pair.latest == manager.sampled_power_at(data.get(CONF_PV_OBSERVED)):
                # A battery can absorb all spare PV, leaving exactly zero export.
                # Derive the flexible solar budget independently from both sides
                # of the site balance. Never count imports or battery discharge.
                if power["battery"] < 0 and power["grid"] <= 0:
                    evidence["green_shared_solar_kw"] = min(
                        evidence["live_surplus_kw"], -power["grid"] - power["battery"] + included
                    )
                if power["grid"] >= 0:
                    return
                # Preserve a shortfall until the synchronized EV draw is added back.
                evidence["green_net_solar_kw"] = min(
                    power["solar"] - gross - max(0.0, -power["battery"]),
                    -power["grid"] - max(0.0, power["battery"]),
                )


@dataclass(frozen=True, slots=True)
class MeterSample:
    """A signed power reading and its source clock from the same snapshot."""

    reported_at: datetime | None
    kw: float | None

    @property
    def deficit_kw(self) -> float:
        return self.kw if self.kw is not None and self.kw > _DEFICIT_THRESHOLD_KW else 0.0


@dataclass(frozen=True, slots=True)
class _MeterPair:
    earliest: datetime
    latest: datetime

    @property
    def synchronized(self) -> bool:
        return self.earliest == self.latest


def _meter_pair(samples: Mapping[str, MeterSample]) -> _MeterPair | None:
    """Require two distinct meters with valid signed readings."""
    times = [
        sample.reported_at for sample in samples.values() if sample.reported_at is not None and sample.kw is not None
    ]
    return _MeterPair(min(times), max(times)) if len(times) == 2 else None


@dataclass(frozen=True, slots=True)
class _DeficitRun:
    vehicle: str
    first: datetime
    latest: datetime
    kw: float


def _observe_deficit(
    previous: dict[frozenset[str], _DeficitRun],
    key: str,
    samples: Mapping[str, MeterSample],
    interval: int,
    charging: bool,
) -> tuple[dict[frozenset[str], _DeficitRun], float]:
    """Track each meter and any simultaneous site shortfall across source changes."""
    max_gap = timedelta(minutes=interval + 1)  # Allow one minute of reporting jitter.
    runs: dict[frozenset[str], _DeficitRun] = {}
    readings = {frozenset({entity}): sample for entity, sample in samples.items()}
    pair = frozenset(samples)
    prior_pair = previous.get(pair)
    timing = _meter_pair(samples)
    if timing and timing.synchronized:
        # Either meter can take over the same shortfall between reports.
        total = sum(sample.deficit_kw for sample in samples.values())
        readings[pair] = MeterSample(timing.latest, total)
    elif (
        timing
        and prior_pair
        and prior_pair.vehicle == key
        and timing.earliest == prior_pair.latest
        and timing.latest - timing.earliest <= max_gap
    ):
        # Keep the last complete pair at its original timestamp between updates.
        readings[pair] = MeterSample(prior_pair.latest, prior_pair.kw)
    deficit = 0.0
    for meters, sample in readings.items():
        at, kw = sample.reported_at, sample.deficit_kw
        if at is None or not kw:
            continue
        prior = previous.get(meters)
        first = at
        if prior and prior.vehicle == key and timedelta(0) <= at - prior.latest <= max_gap:
            first = prior.first
            if not charging and prior.latest - first < _DEFICIT_DURATION:
                continue
        elif not charging:
            # Idle imports before the first charge do not disprove forecast solar.
            continue
        runs[meters] = _DeficitRun(key, first, at, kw)
        if at - first >= _DEFICIT_DURATION:
            # Skewed reports can describe the same shortfall. Only the synchronized
            # pair above can establish a larger total than either meter alone.
            deficit = max(deficit, kw)
    if timing and timing.synchronized and runs:
        # A matched report links the site shortfall to each contributing meter.
        # Either can continue it through a dropout, including after a stop.
        first = min(run.first for run in runs.values())
        for meters, sample in readings.items():
            if kw := sample.deficit_kw:
                runs[meters] = _DeficitRun(key, first, timing.latest, kw)
    return runs, deficit


def _recent_changes(runtime: dict[str, Any], now: datetime) -> list[str]:
    return [
        value
        for value in runtime.get("changes", [])
        if (at := timestamp(value)) is not None and at > now - timedelta(days=1)
    ]


async def clear_green_hold(store: Any) -> None:
    """End the current hold without resetting the rolling adjustment allowance."""
    runtime = store.data.get("ev_green_runtime", {})
    if runtime.get("key"):
        await store.async_save_ev_setting("ev_green_runtime", {"changes": runtime.get("changes", [])})


async def record_adjustment_attempt(store: Any, now: datetime, limit: int) -> list[str] | None:
    """Reserve one adjustment before dispatch and return the ledger to restore if unsent."""
    runtime = store.data.get("ev_green_runtime", {})
    recent = _recent_changes(runtime, now)
    if len(recent) >= limit:
        return None
    await async_save_provisional_ev_setting(
        store,
        "ev_green_runtime",
        {
            **runtime,
            "changes": [*recent, now.isoformat()],
        },
    )
    return recent


async def record_current(store: Any, desired: dict[str, Any], now: datetime, options: Mapping[str, Any]) -> None:
    """Anchor the hold to confirmation, never to an ordinary refresh."""

    runtime = store.data.get("ev_green_runtime", {})
    limit = desired.get("power_limit")
    if not limit or desired.get("vehicle_mode") != GREEN:
        await clear_green_hold(store)
        return
    if (
        runtime.get("key") == desired["vehicle_key"]
        and runtime["amps"] == limit["value"]
        and runtime["entity"] == limit["entity_id"]
    ):
        return
    await store.async_save_ev_setting(
        "ev_green_runtime",
        {
            "key": desired["vehicle_key"],
            "amps": limit["value"],
            "entity": limit["entity_id"],
            "until": (now + hold_duration(options)).isoformat(),
            "changes": _recent_changes(runtime, now),
        },
    )


def vehicle_snapshot(coordinator: Any, key: str) -> dict[str, Any]:
    """Resolve the connected vehicle's measured status and whole-plan estimates."""
    context = getattr(coordinator, "_last_decision_context", None)
    if (
        not context
        or not context.ev_connected
        or coordinator.data is None
        or (context.ev_vehicle_id or DEDICATED) != key
    ):
        return {"status": "disconnected"}
    plan = coordinator.data
    action = min(
        (a for a in plan.actions if a.asset == "ev" and a.execute_not_after > context.created_at),
        key=lambda a: a.execute_not_before,
        default=None,
    )
    desired = action.desired_state if action else {}
    estimates = desired.get("optimization", {})
    # Accepted windows remain in the whole-schedule projection after
    # dispatch. The planner deliberately omits already owned commands.
    readiness = plan.device_plans.get("ev", {}).get("ai_readiness", {})
    reason = decision_text(desired)
    if readiness.get("owned_until"):
        reason = "AI charging window in progress"
    elif action and action.execute_not_before > context.created_at:
        reason = "Green charging scheduled" if desired.get("vehicle_mode") == GREEN else "Charging scheduled"
    elif not action and readiness:
        reason = "No charging scheduled"
    evidence = context.ev_evidence
    cap = evidence.get("power_capability")
    runtime = coordinator.store.data.get("ev_green_runtime", {})
    until = timestamp(runtime.get("until")) if runtime.get("key") == key else None
    adjusting = coordinator.executor.ev_start_limit_feedback
    return {
        "status": "adjusting" if adjusting else "charging" if context.ev_charging else "waiting",
        "current_limit": cap.current if cap and cap.unit == "A" else None,
        "solar_surplus": desired.get("forecast_surplus_kw"),
        "next_adjustment": until if until and until > context.created_at else None,
        "estimated_completion": timestamp(
            readiness.get("estimated_completion")
            or estimates.get("estimated_completion")
            or estimates.get("expected_completion")
        ),
        "departure_soc": readiness.get(
            "projected_soc_percent",
            estimates.get(
                "projected_departure_soc",
                desired.get("max_attainable_soc_percent"),
            ),
        ),
        "charging_decision": reason,
    }
