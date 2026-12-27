"""Read-only calendar platform for upcoming Energy Planner actions."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from functools import cached_property
from math import isfinite
from typing import Any, cast

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant, State, StateMachine, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import battery_policy, battery_runtime
from .ai_ownership import control_windows
from .calendar_history import calendar_records, update_calendar_history
from .climate_inputs import hvac_feedback_is_assumed
from .const import (
    AI_END,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_DAIKIN_CLIMATE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGING,
    CONF_EV_CONTROL_ENABLED,
)
from .coordinator import EnergyPlannerCoordinator
from .entity import (
    EnergyPlannerEntity,
    recorder_safe_identifier,
    recorder_safe_text,
)
from .ev import ev_charging_state
from .export_limit_policy import block_time
from .models import ActionAsset, ActionKind, EnergyPlan, PlanAction
from .plan_presentation import (
    action_load_forecast_attrs,
    action_sentence,
    asset_name,
    decision_data_quality_attrs,
    export_limit_status,
    plain_action,
)
from .safety import strict_bool
from .type_defs import EnergyPlannerConfigEntry

# Read-only entities receive coordinator updates.
PARALLEL_UPDATES = 0

_CONTROL_OPTION_BY_ASSET = {
    ActionAsset.EV: CONF_EV_CONTROL_ENABLED,
    ActionAsset.DAIKIN: CONF_CLIMATE_CONTROL_ENABLED,
    ActionAsset.ENPHASE: CONF_ENPHASE_CONTROL_ENABLED,
    ActionAsset.ENPHASE_EXPORT_LIMIT: CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyPlannerConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the planner action calendar."""
    coordinator: EnergyPlannerCoordinator = entry.runtime_data
    async_add_entities([EnergyPlannerCalendar(coordinator)])


class EnergyPlannerCalendar(EnergyPlannerEntity, CalendarEntity):
    """Calendar of controlled actions in the current committed plan."""

    _attr_translation_key = "plan"

    def __init__(self, coordinator: EnergyPlannerCoordinator) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, "plan_calendar")

    _writing_state = False
    _write_event: CalendarEvent | None = None

    @callback
    def _async_write_ha_state(self) -> None:
        """Share one event across HA's state, attributes and alarm reads."""
        previous = self._writing_state, self._write_event
        self._write_event = self._next_event()
        self._writing_state = True
        try:
            super()._async_write_ha_state()
        finally:
            self._writing_state, self._write_event = previous

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current or next controlled action."""
        return self._write_event if self._writing_state else self._next_event()

    def _next_event(self) -> CalendarEvent | None:
        """Reconcile live feedback and saved history for a fresh read."""
        now = dt_util.utcnow()
        events = _events_with_history(self.coordinator, start_date=now, next_only=True)
        return None if not events else events[0]

    async def async_get_events(
        self,
        hass: HomeAssistant,
        start_date: datetime,
        end_date: datetime,
    ) -> list[CalendarEvent]:
        """Return controlled actions that overlap the requested range."""
        return _events_with_history(
            self.coordinator, start_date=start_date, end_date=end_date,
        )


def _events_with_history(
    coordinator: EnergyPlannerCoordinator, *, start_date: datetime | None = None,
    end_date: datetime | None = None, next_only: bool = False,
) -> list[CalendarEvent]:
    """Combine saved history with live events without changing storage on reads."""
    state = update_calendar_history(
        coordinator.store.data.get("calendar_history"),
        calendar_event_records(coordinator), dt_util.utcnow(),
    )
    # Reconcile complete confirmed history before selecting records. Historical
    # UIDs and running-window matches still participate in that reconciliation,
    # but HA need not validate/deepcopy a CalendarEvent for every elapsed record
    # on each of its state, attributes and alarm-scheduling property reads.
    records = [
        record for record in [*state["history"], *state["pending"], *_ai_attempt_records(coordinator)]
        if (start_date is None or datetime.fromisoformat(record["end"]) > start_date)
        and (end_date is None or datetime.fromisoformat(record["start"]) < end_date)
    ]
    records.sort(key=lambda record: datetime.fromisoformat(record["start"]))
    if next_only:
        records = records[:1]
    return [CalendarEvent(
            start=datetime.fromisoformat(record["start"]), end=datetime.fromisoformat(record["end"]),
            summary=record["summary"], uid=record["uid"],
            description=record.get("description"), location=record.get("location"),
        ) for record in records]


def _ai_attempt_records(coordinator: EnergyPlannerCoordinator) -> list[dict[str, str]]:
    """Show recent sent commands while confirmation or recovery is outstanding."""
    events = []
    for item in coordinator.store.data.get("execution_audit", [])[-20:]:
        if (not isinstance(item, dict) or item.get("command_sent") is not True
                or item.get("result") not in {"pending", "failed"}
                or item.get("decision_source") != "ai"
                or not isinstance(uid := item.get("action_id"), str)
                or (start := _calendar_datetime(item.get("attempted_at"))) is None):
            continue
        asset = item.get("asset")
        if not isinstance(asset, str) or asset not in _CONTROL_OPTION_BY_ASSET:
            continue
        label = asset_name(ActionAsset(asset))
        events.append({
            "start": start.isoformat(), "end": (start + timedelta(seconds=1)).isoformat(),
            "uid": recorder_safe_identifier(f"{uid}-attempt-{start.isoformat()}", max_bytes=255),
            "location": label, "summary": f"{label}: Command attempted",
        })
    return events


class _CalendarPlanView:
    """Use one live mapping and option snapshot for a synchronous calendar build."""

    def __init__(self, coordinator: EnergyPlannerCoordinator, plan: EnergyPlan) -> None:
        self._coordinator = coordinator
        self.data = plan

    def __getattr__(self, name: str) -> Any:
        return getattr(self._coordinator, name)

    @cached_property
    def entry_data(self) -> dict[str, Any]:
        """Resolve vehicle identity through the live owner on the first read."""
        return getattr(self._coordinator, "entry_data", {})

    @cached_property
    def options(self) -> dict[str, Any]:
        """Read merged device control options once for all windows."""
        return self._coordinator.options


def calendar_event_records(
    coordinator: EnergyPlannerCoordinator, plan: EnergyPlan | None = None,
    *, state_overrides: dict[str, Any] | None = None, confirmed_only: bool = False,
    feedback_asset: ActionAsset | None = None,
) -> list[dict[str, str]]:
    """Snapshot the same bounded event metadata that the calendar publishes."""
    records = []
    for event, confirmed_start in _calendar_windows(
        coordinator, plan, state_overrides=state_overrides, confirmed_only=confirmed_only,
        feedback_asset=feedback_asset,
    ):
        record = {
            "start": event.start.isoformat(), "end": event.end.isoformat(),
            "summary": event.summary, "uid": event.uid or "",
            "description": event.description or "", "location": event.location or "",
        }
        if confirmed_start is not None:
            record["confirmed_start"] = confirmed_start.isoformat()
        records.append(record)
    return records


def _calendar_events(coordinator: EnergyPlannerCoordinator) -> list[CalendarEvent]:
    """Return current plan actions as calendar events in time order."""
    return [event for event, _ in _calendar_windows(coordinator)]


def _calendar_windows(
    coordinator: EnergyPlannerCoordinator, plan: EnergyPlan | None = None, *,
    state_overrides: dict[str, Any] | None = None,
    confirmed_only: bool = False, feedback_asset: ActionAsset | None = None,
) -> list[tuple[CalendarEvent, datetime | None]]:
    """Pair each displayed window with independently confirmed start evidence."""
    plan = coordinator.data if plan is None else plan
    if plan is None:
        return []
    coordinator = cast(EnergyPlannerCoordinator, _CalendarPlanView(coordinator, plan))
    confirmed_only = confirmed_only or feedback_asset is not None
    events: list[tuple[CalendarEvent, datetime | None]] = []
    states = dict(state_overrides or {})
    owned = control_windows(coordinator.store.data.get("ownership", {}))
    now = dt_util.utcnow()
    for action in plan.actions:
        if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
            continue  # Its tariff windows remain visible without redundant commands.
        if feedback_asset is not None and action.asset != feedback_asset:
            continue
        if not _calendar_control_enabled(coordinator, action.asset):
            continue
        actual_start = _actual_start(coordinator, action, now, state_overrides=states)
        if actual_start is not None and AI_END in action.desired_state:
            target = "vehicle" if action.asset == ActionAsset.EV else "climate"
            owned_end = _calendar_datetime(owned.get(target, {}).get("end"))
            planned_end = _calendar_datetime(action.desired_state[AI_END])
            if owned_end is None or planned_end is None or planned_end > owned_end:
                actual_start = None
        if confirmed_only and actual_start is None:
            continue
        candidates = (
            _ev_charging_events(action, plan.interval_minutes)
            if action.kind == ActionKind.EV_SCHEDULE else [_calendar_event(action, coordinator)]
        )
        # Delayed feedback can prove that an elapsed allocation actually ran.
        # Prefer the current window; otherwise confirm one latest past window
        # covered by the same physical charging start, keeping its identity unique.
        late_ev_event = None
        if action.asset == ActionAsset.EV and actual_start is not None and not any(
            event.start <= now < event.end for event in candidates
        ):
            late_ev_event = max(
                (event for event in candidates if actual_start < event.end <= now),
                key=lambda event: event.end, default=None,
            )
        for event in candidates:
            confirmed_start = None
            late_confirmed_phase = (
                action.kind == ActionKind.SET_HVAC and actual_start is not None
                and event.start <= now and actual_start <= event.end
            )
            if actual_start is not None and (
                event.start <= now < event.end or late_confirmed_phase or event is late_ev_event
            ):
                confirmed_start = actual_start
                description = event.description or ""
                if action.asset == ActionAsset.EV:
                    description = description.replace(
                        "Planned EV charging window.",
                        "Charging in progress. Estimates cover remaining planned charging.",
                    ).replace("Start charging:", "Remaining plan starts:")
                event = replace(
                    # Acquisition or a later action can finish after the allowed
                    # command window. Retain its confirmed phase, with the same
                    # estimated boundary and a positive interval at exact expiry.
                    event, start=actual_start,
                    summary=event.summary.replace(" (planned)", " (confirmed)"),
                    end=event.end if event.end > actual_start else actual_start + timedelta(seconds=1),
                    description=recorder_safe_text(
                        f"Actual start: {_local_datetime_text(actual_start)}\n{description}", max_bytes=4_096,
                    ),
                    uid=recorder_safe_identifier(
                        f"{coordinator.entry.entry_id}-{action.asset}-{actual_start.isoformat()}", max_bytes=255,
                    ),
                )
            if not confirmed_only or confirmed_start is not None:
                events.append((event, confirmed_start))
    events.extend(_owned_ai_windows(coordinator, now, states, events, feedback_asset))
    if not confirmed_only and _calendar_control_enabled(coordinator, ActionAsset.ENPHASE_EXPORT_LIMIT):
        export = export_limit_status(coordinator)
        windows: list[list[dict[str, Any]]] = []
        for block in export.get("scheduled_blocks", export.get("blocks", [])):
            if (windows and windows[-1][-1]["watts"] == block["watts"]
                    and block_time(windows[-1][-1]["end"]) == block_time(block["start"])):
                windows[-1].append(block)
            else:
                windows.append([block])
        for blocks in windows:
            first, last = blocks[0], blocks[-1]
            desired = "Enabled — 0 W" if first["watts"] == 0 else "Disabled"
            ownership = export.get("ownership", {})
            prices = "\n".join(
                f"• {_local_datetime_text(block_time(block['start']))} to "
                f"{_local_datetime_text(block_time(block['end']))}: {block['price'] * 100:g} c/kWh."
                for block in blocks
            )
            description = (
                f"Planned Export Limit setting: {desired}.\nExport prices:\n{prices}\n"
                f"Confirmed setting: {export.get('confirmed_setting', 'Unknown')}.\n"
                f"Request/status: {export.get('current_state_label', 'Unknown')}.\n"
                f"Last readback: {export.get('feedback', {}).get('last_readback')}.\n"
                f"Control blocker: {export.get('reason')}.\n"
                f"Next eligible setting change: {export.get('next_eligible_change_at')}.\n"
                f"Ownership baseline: {ownership.get('baseline')}.\nPause: {ownership.get('pause')}.\n"
                f"Restoration outstanding: {bool(ownership.get('restoring'))}."
            )
            events.append((CalendarEvent(
                start=block_time(first["start"]), end=block_time(last["end"]),
                summary=f"Enphase Export Limit: {desired} ({'deferred' if export.get('deferred') else 'planned'})",
                description=recorder_safe_text(description, max_bytes=4_096), location="Enphase Export Limit",
                uid=recorder_safe_identifier(
                    f"{coordinator.entry.entry_id}-export-limit-{first['start']}", max_bytes=255),
            ), None))
    if feedback_asset is None:
        events.extend(_battery_windows(coordinator, plan, now, confirmed_only))
    return sorted(events, key=lambda item: item[0].start)


def _battery_windows(
    coordinator: EnergyPlannerCoordinator, plan: EnergyPlan, now: datetime, confirmed_only: bool,
) -> list[tuple[CalendarEvent, datetime | None]]:
    """Separate metered activity from installed schedules and proposed trades."""
    events: list[tuple[CalendarEvent, datetime | None]] = []
    config = getattr(getattr(coordinator, "hass", None), "config", None)
    currency = getattr(config, "currency", None) or ""
    unit = f" {currency}" if currency else ""
    schedule = battery_runtime.journal(coordinator)
    active = schedule.get("operation")
    if active:
        kind = active["schedule_type"]
        label = battery_policy.LABEL[kind]
        start, end = block_time(active["start"]), block_time(active["end"])
        observed_start = _calendar_datetime(schedule.get("observed_start"))
        observed_end = _calendar_datetime(schedule.get("observed_end"))
        uid = f"{coordinator.entry.entry_id}-battery-owned-{active['start']}"
        remaining = start
        if (observed_start is not None and observed_end is not None
                and start <= observed_start < observed_end <= min(now, end)):
            events.append((CalendarEvent(
                start=observed_start, end=observed_end, location=label,
                summary=f"{label} · {battery_policy.OBSERVED[kind]}",
                description="Measured battery activity. Financial benefit remains an estimate.",
                uid=recorder_safe_identifier(f"{uid}-measured", max_bytes=255),
            ), observed_start))
            remaining = observed_end
        if not confirmed_only and remaining < end:
            status = schedule["status"]
            if status == battery_policy.OBSERVED[kind]:
                status = "awaiting measurement"
            events.append((CalendarEvent(
                start=remaining, end=end, location=label,
                summary=f"{label} schedule ({status})",
                description=f"Schedule limit {active['limit']}%. Forecast plan benefit {active['gain']:.2f}{unit}.",
                uid=recorder_safe_identifier(uid, max_bytes=255),
            ), None))
    if confirmed_only or not battery_policy.enabled(coordinator.options):
        return events
    advice = plan.decision_audit.get("battery_export", {})
    for window in advice.get("windows", []):
        operation = window.get("operation", "dtg")
        proposed_start, proposed_end = block_time(window["start"]), block_time(window["end"])
        if active and start < proposed_end and proposed_start < end:
            continue
        label = battery_policy.LABEL[operation]
        detail = ""
        if "target_soc_percent" in window:
            detail = f" Target {window['target_soc_percent']}%. Plan benefit {advice['net_benefit']:.2f}{unit}."
            detail += f" Estimated bill change {window['bill_delta']:+.2f}{unit}."
        suffix = "recommendation only" if advice["execution_blocker"] else "planned"
        events.append((CalendarEvent(
            start=proposed_start, end=proposed_end,
            summary=f"{label} {suffix}",
            description=recorder_safe_text(
                f"{window['reason']}{detail} {advice['execution_blocker']}", max_bytes=4_096),
            location=label,
            uid=recorder_safe_identifier(
                f"{coordinator.entry.entry_id}-battery-{operation}-{window['start']}", max_bytes=255),
        ), None))
    return events


def _owned_ai_windows(
    coordinator: EnergyPlannerCoordinator, now: datetime, states: dict[str, State | None],
    events: list[tuple[CalendarEvent, datetime | None]], feedback_asset: ActionAsset | None,
) -> list[tuple[CalendarEvent, datetime]]:
    """Keep confirmed activity visible while AI ownership has a live deadline."""
    ownership = coordinator.store.data.get("ownership", {})
    windows = control_windows(ownership)
    if not windows:
        return []
    history = coordinator.store.data.get("calendar_history")
    previous = calendar_records(history.get("pending") if isinstance(history, dict) else None)
    entries = []
    for asset, target in (
        (ActionAsset.EV, "vehicle"), (ActionAsset.DAIKIN, "climate"), (ActionAsset.ENPHASE, "battery"),
    ):
        record = windows.get(target)
        if (record is None or (feedback_asset is not None and asset != feedback_asset)
                or not _calendar_control_enabled(coordinator, asset)
                or (end := _calendar_datetime(record.get("end"))) is None or end <= now):
            continue
        label = asset_name(asset)
        if any(event.location == label and started is not None and event.end > now for event, started in events):
            continue
        started, summary = _owned_ai_start(coordinator, ownership, asset, record, states)
        reserved = _calendar_datetime(record.get("reserved_at"))
        if started is None or started > now or reserved is None or started < reserved:
            continue
        uid = recorder_safe_identifier(f"{coordinator.entry.entry_id}-{asset}-{started.isoformat()}", max_bytes=255)
        saved = next((item for item in previous if item["uid"] == uid), {})
        entries.append((CalendarEvent(
            start=started, end=end, summary=saved.get("summary", summary), location=label,
            description=saved.get("description", "Confirmed device activity with a scheduled release."),
            uid=uid,
        ), started))
    return entries


def _owned_ai_start(
    coordinator: EnergyPlannerCoordinator, ownership: dict[str, Any], asset: ActionAsset,
    record: dict[str, Any], observed: dict[str, State | None],
) -> tuple[datetime | None, str]:
    states = coordinator.hass.states
    mapping = coordinator.entry_data
    if asset == ActionAsset.EV:
        state = _read_calendar_state(states, mapping.get(CONF_EV_CHARGING), observed)
        start = state.last_changed if state is not None and ev_charging_state(state.state) is True else None
        return start, "EV: Charging window"
    if asset == ActionAsset.DAIKIN:
        state = _read_calendar_state(states, mapping.get(CONF_DAIKIN_CLIMATE), observed)
        control = ownership.get("hvac_control", {})
        expected = record.get("intent", {}).get("hvac_mode")
        started = _calendar_datetime(control.get("phase_started_at")) if (
            control.get("main_state_committed") and not control.get("required_evidence_lost")
            and state is not None and state.state == expected and not hvac_feedback_is_assumed(state)
        ) else None
        return started, "Climate: Conditioning (confirmed)"
    entity = mapping.get(CONF_ENPHASE_PROFILE)
    state = _read_calendar_state(states, entity, observed)
    start = state.last_changed if (
        record.get("confirmed") is True and record.get("entity_id") == entity
        and state is not None and state.state == record.get("profile")
    ) else None
    return start, "Enphase: Profile active (confirmed)"


def _read_calendar_state(
    states: StateMachine, entity_id: str | None, cache: dict[str, State | None],
) -> State | None:
    """Reuse the first read of an entity across one calendar build."""
    if not entity_id:
        return None
    if entity_id not in cache:
        cache[entity_id] = states.get(entity_id)
    return cache[entity_id]


def _actual_start(
    coordinator: EnergyPlannerCoordinator, action: PlanAction, now: datetime,
    *, state_overrides: dict[str, Any] | None = None,
) -> datetime | None:
    """Use confirmed live delivery or committed phase ownership, never a plan timestamp."""
    mapping = getattr(coordinator, "entry_data", {})
    states = getattr(coordinator.hass, "states", None)
    if states is None:
        return None
    if state_overrides is None:
        state_overrides = {}
    if action.asset == ActionAsset.EV and action.kind in {ActionKind.EV_SCHEDULE, ActionKind.EV_START}:
        state = _read_calendar_state(states, mapping.get(CONF_EV_CHARGING), state_overrides)
        if state is None or ev_charging_state(state.state) is not True:
            return None
        start = getattr(state, "last_changed", None)
    elif action.asset == ActionAsset.DAIKIN and action.kind == ActionKind.SET_HVAC:
        control = coordinator.store.data.get("ownership", {}).get("hvac_control", {})
        if not isinstance(control, dict):
            return None
        state = _read_calendar_state(states, mapping.get(CONF_DAIKIN_CLIMATE), state_overrides)
        if (not control.get("main_state_committed") or control.get("required_evidence_lost")
                or state is None or state.state not in {"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"}
                or hvac_feedback_is_assumed(state)
                or (state.state == "off" and action.desired_state.get("hvac_mode") != "off")
                or (action.desired_state.get("hvac_mode") is not None
                    and state.state != action.desired_state["hvac_mode"])
                or not action.desired_state.get("phase")
                or control.get("phase") != action.desired_state["phase"]):
            return None
        start = dt_util.parse_datetime(str(control.get("phase_started_at", "")))
    else:
        return None
    return start if isinstance(start, datetime) and start.tzinfo is not None and start <= now else None


def _calendar_control_enabled(
    coordinator: EnergyPlannerCoordinator,
    asset: ActionAsset,
) -> bool:
    """Return whether the asset is selected for device control."""
    return strict_bool(coordinator.options.get(_CONTROL_OPTION_BY_ASSET[asset]), default=False)


def _ev_charging_events(
    action: PlanAction,
    interval_minutes: int,
) -> list[CalendarEvent]:
    """Expand allocated EV slots into complete contiguous charging windows."""
    interval = timedelta(minutes=interval_minutes)
    valid_slots = _valid_ev_charging_slots(action)
    windows: list[dict[str, Any]] = []
    details = {item.get("valid_at"): item for item in action.desired_state.get("allocated_slots", [])
               if isinstance(item, dict)}
    for start, charge_kw, allocation_source in valid_slots:
        item = details.get(start.isoformat(), {})
        interval_start = dt_util.parse_datetime(str(item.get("interval_start", "")))
        interval_end = dt_util.parse_datetime(str(item.get("interval_end", "")))
        end = start + interval
        energy_kwh = charge_kw * interval_minutes / 60
        if (interval_start is not None and interval_end is not None
                and interval_start.tzinfo is not None and interval_end.tzinfo is not None
                and start <= interval_start < interval_end <= end):
            start, end = interval_start, interval_end
            energy = item.get("energy_kwh")
            if isinstance(energy, int | float) and isfinite(energy) and energy >= 0:
                energy_kwh = energy
        if windows and start == windows[-1]["end"] and allocation_source == windows[-1]["allocation_source"]:
            windows[-1]["end"] = end
            windows[-1]["energy_kwh"] += energy_kwh
            windows[-1]["charge_rates"].add(charge_kw)
        else:
            windows.append(
                {
                    "start": start,
                    "end": end,
                    "energy_kwh": energy_kwh,
                    "charge_rates": {charge_kw},
                    "allocation_source": allocation_source,
                }
            )
    # The reason/constraint evidence is common to every window. Expanding a
    # fragmented schedule must not rebuild the entire action payload per slot.
    if not windows:
        return []
    presentation = plain_action(action)
    presentation["ev_start_comparison_details"] = _ev_start_comparison_details(
        action.desired_state.get("start_comparison"),
    )
    return [
        _ev_charging_event(action, window, index, presentation)
        for index, window in enumerate(windows, start=1)
    ]


def _valid_ev_charging_slots(action: PlanAction) -> list[tuple[datetime, float, str]]:
    """Return finite, timezone-aware charging slots without breaking the calendar."""
    valid_slots: list[tuple[datetime, float, str]] = []
    for item in action.desired_state.get("allocated_slots", []):
        if not isinstance(item, dict) or not item.get("valid_at"):
            continue
        start = dt_util.parse_datetime(str(item["valid_at"]))
        charge_kw_value = item.get("charge_kw")
        if not isinstance(charge_kw_value, str | int | float):
            continue
        try:
            charge_kw = float(charge_kw_value)
        except (TypeError, ValueError):
            continue
        if start is None or start.tzinfo is None or not isfinite(charge_kw) or charge_kw <= 0:
            continue
        allocation_source = str(item.get("allocation_source") or "ready_by")
        valid_slots.append((start, charge_kw, allocation_source))
    return sorted(valid_slots, key=lambda item: item[0])


def _ev_charging_event(
    action: PlanAction,
    window: dict[str, Any],
    index: int,
    details: dict[str, Any],
) -> CalendarEvent:
    """Render one complete EV charging window."""
    start = window["start"]
    end = window["end"]
    rates = sorted(float(rate) for rate in window["charge_rates"])
    rate_text = f"{rates[0]:g} kW" if len(rates) == 1 else f"{rates[0]:g}-{rates[-1]:g} kW"
    description_lines = ["Planned EV charging window."]
    if mode := action.desired_state.get("vehicle_mode"):
        from .ev_modes import decision_text

        description_lines.append(f"Charging mode · {mode.replace('_', ' ').capitalize()}")
        description_lines.append(decision_text(action.desired_state))
    _append_description_section(
        description_lines,
        "Schedule",
        [
            f"Start charging: {_local_datetime_text(start)}",
            f"Stop charging: {_local_datetime_text(end)}",
        ],
    )
    charging_details = [
        f"Power: {rate_text}",
        f"Estimated energy: {window['energy_kwh']:.2f} kWh",
    ]
    target = action.desired_state.get("target_soc_percent")
    if target is not None:
        charging_details.append(f"Target SOC: {target}%")
    ready_by = action.desired_state.get("ready_by")
    if ready_by:
        charging_details.append(f"Ready by: {ready_by}")
    daylight = action.desired_state.get("daylight_lowest_cost")
    allocation_source = str(window.get("allocation_source") or "ready_by")
    if isinstance(daylight, dict) and daylight.get("selected") and allocation_source == "daylight":
        charging_details.append("Policy: Lowest effective-cost daylight charging")
        charging_details.append("Allocation: Daylight preference")
        for key, label in (
            ("window_start_utc", "Sunrise"),
            ("window_end_utc", "Sunset"),
        ):
            instant = dt_util.parse_datetime(str(daylight.get(key, "")))
            if instant is not None:
                charging_details.append(f"{label}: {_local_datetime_text(instant)}")
    elif isinstance(daylight, dict) and daylight.get("selected") and allocation_source == "ready_by_fallback":
        charging_details.append("Policy: Ready-by fallback after daylight preference")
        charging_details.append("Allocation: Ready-by fallback")
    evidence = action.desired_state.get("optimization")
    if isinstance(evidence, dict):
        for key, label in (
            ("strategy", "Strategy"), ("expected_completion", "Expected completion"),
            ("conservative_completion", "Conservative completion"),
            ("latest_validated_start", "Latest validated start"),
            ("projected_departure_soc", "Projected departure SOC (%)"), ("charging_model_source", "Charging model"),
            ("capacity_excluded_slots", "Capacity exclusions"), ("battery_cost_reason", "Battery cost model"),
            ("modelled_incremental_cost", "Modelled incremental cost"), ("emergency_policy", "Price policy"),
            ("emergency_spend_used", "Emergency spending used"),
            ("emergency_budget_remaining", "Emergency budget remaining"),
            ("retained_schedule_saving", "Modelled saving over retained schedule"),
            ("schedule_change_reason", "Schedule decision"), ("search_status", "Search status"),
        ):
            if evidence.get(key) is not None:
                charging_details.append(f"{label}: {evidence[key]}")
        physical = evidence.get("physical_power_by_time", {})
        intervals = evidence.get("allocation_intervals", {})
        rates = [float(value) for instant, value in physical.items()
                 if start <= datetime.fromisoformat(intervals.get(instant, {}).get("interval_start", instant)) < end]
        if rates:
            charging_details[0] = f"Physical limit: {min(rates):g}-{max(rates):g} kW; modelled average: {rate_text}"
    charging_details.extend(details.get("ev_start_comparison_details", ()))
    _append_description_section(description_lines, "Charging", charging_details)
    _append_description_section(
        description_lines,
        "Why",
        [details.get("why", "No reason was recorded.")],
    )
    constraints = details.get("constraints")
    if constraints:
        _append_description_section(description_lines, "Constraints", constraints)
    return CalendarEvent(
        start=start,
        end=end,
        summary=recorder_safe_text("EV: Charging window", max_bytes=255),
        description=recorder_safe_text("\n".join(description_lines), max_bytes=4_096),
        location=recorder_safe_text("EV", max_bytes=255),
        uid=recorder_safe_identifier(f"{action.action_id}-window-{index}", max_bytes=255),
    )


def _ev_start_comparison_details(comparison: Any) -> list[str]:
    """Describe the two candidates once for all charging windows."""
    if not isinstance(comparison, dict):
        return []
    details = []
    for key, label in (("start_now", "Start now"), ("wait", "Wait")):
        candidate = comparison.get(key)
        if candidate is None:
            details.append(f"{label}: no schedule validated")
            continue
        begins = _local_datetime_text(datetime.fromisoformat(candidate["start"]))
        finish = candidate["conservative_completion"]
        outcome = (f"finish {_local_datetime_text(datetime.fromisoformat(finish))}" if finish
                   else f"projected SOC {candidate['projected_soc']:g}%")
        details.append(f"{label}: start {begins}, {outcome}, estimated cost {candidate['estimated_cost']:.4f}")
    return details


def _local_datetime_text(value: datetime) -> str:
    """Format a calendar timestamp in Home Assistant's configured timezone."""
    local = dt_util.as_local(value)
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{local:%a} {local.day} {local:%b %Y}, {clock} {local:%Z}"


def _calendar_event(action: PlanAction, coordinator: EnergyPlannerCoordinator) -> CalendarEvent:
    """Convert a controlled action to a Home Assistant calendar event."""
    details = plain_action(action)
    description_lines = [action_sentence(action)]
    _append_description_section(
        description_lines,
        "Why",
        [details.get("why", "No reason was recorded.")],
    )
    data_quality = decision_data_quality_attrs(coordinator)
    if data_quality.get("status") != "Good":
        _append_description_section(
            description_lines,
            "Data quality",
            [data_quality.get("summary", "Limited input data.")],
        )
    constraints = details.get("constraints")
    if constraints:
        _append_description_section(description_lines, "Constraints", constraints)
    desired_state = details.get("desired_state")
    if isinstance(desired_state, dict):
        schedule: list[str] = []
        planned_state: list[str] = []
        for key, value in desired_state.items():
            if str(key).casefold().endswith("reason"):
                continue
            detail = _calendar_detail(str(key), value)
            if _calendar_datetime(value) is not None:
                schedule.append(detail)
            else:
                planned_state.append(detail)
        _append_description_section(description_lines, "Schedule", schedule)
        _append_description_section(description_lines, "Planned state", planned_state)
    load_forecast = action_load_forecast_attrs(coordinator, action.action_id)
    if load_forecast:
        expected = load_forecast.get("expected_kw")
        conservative = load_forecast.get("conservative_kw")
        forecast_details = [
            f"Status: {_display_value(load_forecast.get('status', 'unknown'))}",
            f"Expected load: {_power_text(expected)}",
            f"Conservative load: {_power_text(conservative)}",
        ]
        valid_at = _calendar_datetime(load_forecast.get("valid_at"))
        if valid_at is not None:
            forecast_details.append(f"Forecast time: {_local_datetime_text(valid_at)}")
        _append_description_section(
            description_lines,
            "Load forecast",
            forecast_details,
        )
    start, end = action.execute_not_before, action.execute_not_after
    if (ai_end := _calendar_datetime(action.desired_state.get(AI_END))) is not None and ai_end > start:
        end = ai_end
    summary = f"{asset_name(action.asset)}: {details['action']}"
    phase = action.desired_state.get("phase")
    if action.asset == ActionAsset.DAIKIN:
        phase_end = {
            "preconditioning": "precondition_end", "pre_peak_coast": "period_start", "peak_coast": "period_end",
        }.get(str(phase))
        if phase_end:
            boundary = _calendar_datetime(action.desired_state.get(phase_end))
            if boundary is not None and boundary > start:
                end = boundary
            target = (action.desired_state.get("precondition_target")
                      if phase == "preconditioning" and action.desired_state.get("equipment_compensation")
                      else action.desired_state.get("target_temperature"))
            if target is not None:
                label = ("Pre-heat" if action.desired_state.get("hvac_mode") == "heat" else "Pre-cool"
                         ) if phase == "preconditioning" else "Coast"
                verb = "to" if phase == "preconditioning" else "at"
                summary = f"Climate: {label} {verb} {float(target):g} °C (planned)"
        elif action.kind == ActionKind.RELEASE_HVAC:
            end = start + timedelta(seconds=1)
            summary = "Climate: Release climate control (planned)"
        elif action.desired_state.get("hvac_mode") == "off":
            end = start + timedelta(seconds=1)
            summary = "Climate: Keep off while away (planned)"
        _append_description_section(description_lines, "Command eligibility", [
            f"From {_local_datetime_text(action.execute_not_before)} to "
            f"{_local_datetime_text(action.execute_not_after)}. This is not the operating duration.",
        ])
    uid = action.action_id
    if action.asset == ActionAsset.ENPHASE and AI_END in action.desired_state:
        uid = f"{uid}-window"
    return CalendarEvent(
        start=start,
        end=end,
        summary=recorder_safe_text(summary, max_bytes=255),
        description=recorder_safe_text("\n".join(description_lines), max_bytes=4_096),
        location=recorder_safe_text(asset_name(action.asset), max_bytes=255),
        uid=recorder_safe_identifier(uid, max_bytes=255),
    )


def _append_description_section(lines: list[str], heading: str, items: list[Any]) -> None:
    """Append a spaced, bulleted calendar-description section."""
    visible_items = [str(item) for item in items if item not in (None, "")]
    if not visible_items:
        return
    lines.extend(["", heading, *(f"• {item}" for item in visible_items)])


def _calendar_detail(label: str, value: Any) -> str:
    """Return one readable planned-state detail with units and local time."""
    rendered_label = label
    rendered_value = _calendar_value_text(value)
    lower_label = label.casefold()
    if lower_label.endswith(" c") and isinstance(value, int | float):
        rendered_label = label[:-2]
        rendered_value = f"{value:g} °C"
    elif lower_label.endswith(" kw") and isinstance(value, int | float):
        rendered_label = label[:-3]
        rendered_value = f"{value:g} kW"
    elif lower_label.endswith(" percent") and isinstance(value, int | float):
        rendered_label = label[:-8]
        rendered_value = f"{value:g}%"
    return f"{rendered_label}: {rendered_value}"


def _calendar_value_text(value: Any) -> str:
    """Render a calendar detail without raw datetimes or Python containers."""
    parsed = _calendar_datetime(value)
    if parsed is not None:
        return _local_datetime_text(parsed)
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(_calendar_value_text(item) for item in value)
    if isinstance(value, dict):
        return "; ".join(f"{key}: {_calendar_value_text(item)}" for key, item in value.items())
    return str(value)


def _calendar_datetime(value: Any) -> datetime | None:
    """Parse one timezone-aware calendar timestamp."""
    parsed: datetime | None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
    else:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _power_text(value: Any) -> str:
    """Return a compact forecast-power label."""
    return "Unknown" if not isinstance(value, int | float) else f"{value:.2f} kW"


def _display_value(value: Any) -> str:
    """Return a short title-cased calendar value."""
    return str(value).replace("_", " ").title()
