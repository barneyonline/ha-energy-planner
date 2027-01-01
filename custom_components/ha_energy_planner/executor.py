"""Execution gate for Energy Planner."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from homeassistant.core import Context, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event
from homeassistant.util import dt as dt_util

from .action_limits import EXPORT_ACTION_CAP_REACHED, action_budget, budget_history
from .adapter_helpers import available_state, preserve_cancellation
from .adapter_helpers import profile_control_service as _profile_control_service_for_target
from .ai_ownership import acquisition_rejection as ai_acquisition_rejection
from .ai_ownership import (
    async_confirm_enphase_end,
    async_continue_end,
    async_discard_unsent_end,
    async_reserve_end,
    configured_window,
    enphase_end_record,
)
from .ai_ownership import has_end as has_ai_end
from .climate_inputs import hvac_feedback_is_observed, temperature_targets_match
from .climate_runtime import command_rejection
from .command_models import ControlAction, ManualControlAction
from .command_models import ev_action_wants_power as _ev_action_wants_power
from .const import (
    AI_CONTINUATION,
    AI_END,
    AI_ESTIMATED_PRECONDITIONING,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_MIN_SOC_PERCENT,
    CONF_BATTERY_SOC,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_MANUAL_OVERRIDE,
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_DAIKIN_CLIMATE,
    CONF_DAIKIN_POWER,
    CONF_DRY_RUN,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONFIRMATION_RETRIES,
    CONF_EV_CONFIRMATION_TIMEOUT_SECONDS,
    CONF_EV_CONNECTED,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_SMART_CHARGING,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HOUSEHOLD_LOAD,
    CONF_HVAC_ZONE_MAPPINGS,
    CONF_MAX_DAILY_CLIMATE_ACTIONS,
    CONF_MAX_DAILY_ENPHASE_ACTIONS,
    CONF_MAX_DAILY_EV_ACTIONS,
    CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS,
    CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED,
    CONF_PLANNER_ENABLED,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PV_OBSERVED,
    DOMAIN,
    EV_RESERVATION_EXTERNAL_BASELINE,
    EV_RESERVATION_EXTERNAL_POWER_OPTIONS,
    EV_RESERVATION_EXTERNAL_TOPOLOGY,
    EV_RESERVATION_HANDOFF_PENDING,
    EV_RESERVATION_RETAIN_WHEN_UNLOADED,
    EV_SIGNAL_CLOCK_HANDOFFS,
    HVAC_DRY_RELEASE_DURING_OFF_START,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
    HVAC_PENDING_AUTOMATION_OFF,
    HVAC_ROLLBACK_TARGET_FAULTS,
    HVAC_ZONE_SETTLE_MAX_SECONDS,
    HVAC_ZONE_SETTLE_SECONDS,
    STARTUP_WARMUP_SECONDS,
    STATE_UNKNOWN_VALUES,
)
from .constraints import ConstraintValidator, _action_window_contains, _projected_grid_flows_kw
from .discovery import CapabilityDiscovery
from .enphase_adapter import PROFILE_SUPERSEDED, EnphaseCommandResult, EnphaseProfileAdapter
from .enphase_charger import (
    acquire_manual,
    async_forget_native_mode,
    charger_entities,
    manual_handover_required,
    metered_entities,
    native_mode,
    session_amps,
    update_pending,
)
from .enphase_control import (
    EnphaseControlTransaction,
    ProfileRestoreAttempt,
    clear_profile_ownership,
    pending_profile_guard,
)
from .enphase_export_limit import (
    ExportLimitControl,
    RetryApply,
    expected_setting_matches,
    owned_feedback_issue,
    preserve_retry_on_reload,
)
from .enphase_export_limit import evidence as export_limit_evidence
from .enphase_export_limit import target_identity as export_target_identity
from .ev import (
    ev_charger_control_entity,
    ev_charging_state_for_stop,
    ev_charging_state_proves_active,
    ev_charging_state_proves_safe,
)
from .ev_adapter import EVChargerAdapter, EVCommandResult, vehicle_refusal_snapshot
from .ev_control import (
    _positive_float,
    ev_grid_headroom_reason,
    ev_requested_load_kw,
    other_ev_capacity,
    reserve_ev_grid_capacity,
)
from .ev_modes import DEDICATED, GREEN, NOW
from .ev_policy import (
    EV_CONTROL_STILL_ON,
    EV_METER_GRACE,
    finite,
    native_limit_value_matches,
    power_capability,
    power_limit_options,
)
from .ev_resilience import load_sample_timestamp, stale_load_source_since
from .ev_runtime import (
    EV_CAP_FEEDBACK_CLOCK_INVALID,
    EV_RETIRED_CAP_KW,
    MAX_EV_CAP_HISTORY,
    EVImplicitSignalClock,
    EVRestoreFeedback,
    NativeEVStopObservations,
    allocation_deadline,
    check_ev_cap_feedback_clock,
    ev_cap_may_become_active,
    invalidate_ev_cap_feedback_clock,
    premium_lease_active,
    premium_price,
    price_stop_required,
    settle_spending,
    timestamp,
)
from .ev_telemetry import (
    current_sample_reported_at,
    matching_vehicle_refusal,
    measured,
    reported_at,
    sample_ev,
    stop_signal_reported_at,
    suspension_identity,
    synchronized_power,
    unverified_positive_power,
    updated_ev_signal_clock,
    vehicle_suspension_evidence,
)
from .export_limit_policy import EXPORT_ASSET, matches_export_tariff
from .forecasts import import_interval_status, live_import_interval
from .hvac_adapter import DaikinHVACAdapter, HVACCommandResult
from .hvac_control import (
    HVACOwnershipTransaction,
    copy_off_start_recovery,
    copy_pending_confirmation,
    discard_superseded_confirmation,
    pending_hvac_confirmation,
)
from .hvac_cycle import HvacModeFeedback, cycle_active, reconcile_cycle, record_cycle
from .load_forecast import normalize_power_kw
from .models import (
    ActionAsset,
    ActionKind,
    ActionOutcome,
    DecisionContext,
    DecisionSlot,
    EnergyPlan,
    InputHealth,
    OutcomeResult,
    PlanAction,
    PlannerMode,
)
from .notifications import cancel_deferred_persistent_notification, defer_persistent_notification
from .ownership import OwnershipState
from .planner import asset_meets_confidence_threshold
from .planner_values import as_utc, parse_datetime, parse_utc_datetime
from .planning_grid import slot_end, slots_from
from .preflight import production_evidence_fingerprint
from .safety import (
    DRY_RUN_READY_CYCLES_REQUIRED,
    control_pause_reason,
    ev_stop_failure_paused,
    is_restored_state,
    parse_production_state,
    strict_bool,
    update_control_pause,
)
from .storage import PlannerStore
from .vehicle_runtime import below_target, clear_green_hold, record_adjustment_attempt, record_current
from .vehicles import connection, state_value
from .zone_control import live_rejection as live_zone_control_rejection
from .zone_control import shared_room_rejection, superseded_entities

_LOGGER = logging.getLogger(__name__)

_PLAN_UNSAFE_NOTIFICATION_ID = "ha_energy_planner_plan_unsafe"
_GRID_LIMIT_NOTIFICATION_ID = "ha_energy_planner_grid_limit_fallback"
_RETIRED_FALLBACK_NOTIFICATION_ID = "ha_energy_planner_haeo_fallback"
_EV_INTERRUPTED_NOTIFICATION_ID = "ha_energy_planner_ev_interrupted"
_EV_INFEASIBLE_NOTIFICATION_ID = "ha_energy_planner_ev_infeasible"
_HVAC_CAPABILITY_NOTIFICATION_ID = "ha_energy_planner_hvac_capability"
_STARTUP_RECOVERY_NOTIFICATION_ID = "ha_energy_planner_startup_recovery"
_RESTORE_NOTIFICATION_ID = "ha_energy_planner_restore_safe_state"
_RESTORE_ASSETS = frozenset({"ev", "daikin", "enphase", EXPORT_ASSET})
_UNOWNED_ENPHASE_STARTUP_RESTORE_REASONS = frozenset(
    {
        "production_evidence_contract_changed",
        "startup_auto_recovery",
        "startup_control_paused",
    }
)
_UNAVAILABLE_ENPHASE_FALLBACK_REASONS = frozenset(
    {
        "enphase_profile_entity_unavailable",
        "enphase_profile_no_longer_offered",
        "enphase_profile_roles_invalid",
    }
)
_PLAN_FALLBACK_NOTIFICATION_IDS = (
    _PLAN_UNSAFE_NOTIFICATION_ID,
    _GRID_LIMIT_NOTIFICATION_ID,
    _EV_INFEASIBLE_NOTIFICATION_ID,
    _HVAC_CAPABILITY_NOTIFICATION_ID,
)
PLAN_FALLBACK_STARTUP_NOTIFICATION_GRACE = timedelta(seconds=STARTUP_WARMUP_SECONDS)
ACTION_BACKOFF_DURATION = timedelta(minutes=10)
EV_SAFETY_STOP_RETRY_WINDOW = timedelta(hours=24)
MAX_EV_SAFETY_STOP_ATTEMPTS_PER_24H = 3
CONFLICT_DETECTION_WINDOW = timedelta(minutes=2)
_MISSING = object()
_EV_COMMAND_ENTITY_OWNERSHIP_KEY = "ev_smart_charging_command_entity_id"
_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY = "ev_smart_charging_control_topology"
_EV_CAPACITY_INPUTS_OWNERSHIP_KEY = "ev_smart_charging_capacity_inputs"
_EV_OWNERSHIP_KEYS = (
    "ev_smart_charging_state",
    _EV_COMMAND_ENTITY_OWNERSHIP_KEY,
    _EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY,
    _EV_CAPACITY_INPUTS_OWNERSHIP_KEY,
)
_EV_SAFETY_STOP_FAILED_AT_KEY = "ev_safety_stop_failed_at"
_EV_SAFE_STOP_CONFIRMED_AT_KEY = "ev_safe_stop_confirmed_at"
_PLAN_SUPERSEDED_BEFORE_DISPATCH = "plan_superseded_before_dispatch"
_EV_PREMIUM_LEASE_MISSING = "ev_premium_lease_missing"
_EV_SAFETY_STOP_BLOCKED_UNTIL_KEY = "ev_safety_stop_blocked_until"
_EV_GRID_SHEDDING_CLAIM_KEY = "ev_grid_shedding_entry_id"
_HVAC_MAIN_STATE_OWNERSHIP_KEY = "main_state"
_PENDING_HVAC_MANUAL_OVERRIDE_KEY = "manual_override_detected"
_PENDING_HVAC_MANUAL_ZONE_IDS_KEY = "manual_zone_entity_ids"
_EV_CONTROL_TOPOLOGY_KEYS = (
    "ev_power_limit_entity",
    "ev_power_entity",
    "ev_energy_entity",
    CONF_EV_CHARGER,
    CONF_EV_SMART_CHARGING,
    CONF_EV_CHARGING,
)
_EV_SAFETY_PLAN_ISSUES = frozenset(
    {
        "grid_import_limit_exceeded",
    }
)


@dataclass(frozen=True, slots=True)
class _NativeEVRelease:
    adapter: EVChargerAdapter
    result: EVCommandResult
    stopped_at: datetime
    result_index: int
    reason_index: int
    restore_active_baseline: bool


@dataclass(slots=True)
class _EVDispatch:
    """Distinguish failed preparation from an interrupted actuator call."""

    previous_expected_start: datetime | None = None
    may_have_dispatched: bool = False
    new_manual_baseline: bool = False


@dataclass(slots=True)
class _ProvisionalEVCapacity:
    entry_data: dict[str, Any]
    options: dict[str, Any]
    retained_load_kw: float


@dataclass(slots=True)
class _EVSignalClockHandoff:
    binding: tuple[str | None, str | None, str | None, str | None, str | None]
    signals: dict[str, tuple[EVImplicitSignalClock, State | None]]
    clocks: dict[str, EVImplicitSignalClock]
    subscriptions: list[Callable[[], None]] = field(default_factory=list)

    def observe(
        self,
        hass: HomeAssistant,
        reservations: dict[str, dict[str, Any]],
        entry_id: str,
        rate_kw: float,
        grid_limit_kw: float,
        cap_options: dict[str, Any],
        *,
        native: bool,
    ) -> None:
        """Retain original device evidence while neither coordinator is running."""
        control_id, charging_id, connection_id, limit_id, power_id = self.binding
        signal_ids = (control_id, charging_id, connection_id, power_id)
        reports = tuple(dict.fromkeys(entity for entity in signal_ids if entity))
        sources = (*reports, limit_id) if limit_id and limit_id not in reports else reports
        if self.subscriptions or not sources:
            return

        def cap_kw(state: State | None) -> float:
            limit = power_capability(state, cap_options)
            return limit.current * limit.kw_per_unit if limit is not None else 0.0

        def reserve(at: datetime) -> dict[str, Any] | None:
            reservation = reservations.get(entry_id)
            if reservation is None and native:
                limit_state = hass.states.get(limit_id) if limit_id else None
                reservation = reservations[entry_id] = {
                    "load_kw": max(rate_kw, cap_kw(limit_state)),
                    "limit_kw": grid_limit_kw,
                    "reserved_at": at.isoformat(),
                    EV_RESERVATION_RETAIN_WHEN_UNLOADED: True,
                }
            return reservation

        def retain_power(
            state: State | None,
            receipt: datetime | None,
            clock: EVImplicitSignalClock | None,
            now: datetime,
            boundary: datetime | None,
        ) -> None:
            at = current_sample_reported_at(state, now, received_at=receipt, signal_clock=clock)
            draw: float | None
            if at is None:
                fallback = unverified_positive_power(state, now, receipt)
                if fallback is None:
                    return
                draw, receipt = fallback
            else:
                draw = measured(state, now, "power")
                receipt = at
            if not draw:
                return
            reservation = reserve(receipt)
            if reservation is None:
                return
            activity_changed = at is None and _note_ev_activity(reservation, receipt)
            proof_changed = _retain_ev_cap_readback(reservation, draw, at)
            if boundary is not None and at is not None and at < boundary:
                if proof_changed:
                    reservation[EV_RESERVATION_HANDOFF_PENDING] = True
                return
            observed = _positive_float(reservation.get("observed_load_kw"))
            load_increased = _raise_ev_draw_reservation(reservation, draw)
            draw_changed = _note_ev_draw_report(reservation, draw, at)
            if activity_changed or proof_changed or load_increased or draw > observed or draw_changed:
                reservation[EV_RESERVATION_HANDOFF_PENDING] = True
            if not native and limit_id is not None:
                retain_limit(hass.states.get(limit_id), observed_draw=draw)

        def retain_limit(state: State | None, *, observed_draw: float | None = None) -> None:
            current = reservations.get(entry_id)
            if current is None or (limit := cap_kw(state)) <= _positive_float(current.get("load_kw")):
                return
            if not native:
                topology = _external_ev_topology(current)
                if observed_draw is None:
                    meter = hass.states.get(power_id) if power_id else None
                    observed_draw = measured(meter, dt_util.utcnow(), "power") or 0
                if topology is None or not _external_ev_limit_supported(hass, topology, observed_draw):
                    return
            current.update(load_kw=limit, observed_limit_kw=limit)
            current.pop("confirmed_power_limit", None)
            current[EV_RESERVATION_HANDOFF_PENDING] = True

        def retain(entity_id: str, state: State | None, previous: State | None, receipt: datetime | None) -> None:
            now = dt_util.utcnow()
            boundary = None
            if (current := reservations.get(entry_id)) is not None:
                boundary, clock_changed = check_ev_cap_feedback_clock(current, now)
                if clock_changed:
                    current[EV_RESERVATION_HANDOFF_PENDING] = True
            if entity_id == limit_id:
                retain_limit(state)
                return
            changed_clock, clock = updated_ev_signal_clock(
                state,
                previous,
                self.clocks.get(entity_id),
                receipt,
            )
            if clock is not None:
                self.clocks[entity_id] = clock
                self.signals[entity_id] = (clock, state)
            else:
                self.clocks.pop(entity_id, None)
                self.signals.pop(entity_id, None)
            if entity_id == power_id:
                retain_power(state, receipt, clock, now, boundary)
            elif state is not None:
                previous_activity = (
                    None
                    if changed_clock or "sampled_at_utc" in state.attributes
                    else getattr(
                        previous,
                        "state",
                        None,
                    )
                )
                if (
                    ev_cap_may_become_active(
                        entity_id,
                        previous_activity,
                        state.state,
                        control_ids=(control_id,),
                        charging_id=charging_id,
                    )
                    and (
                        at := stop_signal_reported_at(
                            state,
                            now,
                            received_at=receipt,
                            implicit_clock=clock,
                        )
                    )
                    is not None
                ):
                    current = reserve(at)
                    if current is None:
                        return
                    if _note_ev_activity(current, at):
                        current[EV_RESERVATION_HANDOFF_PENDING] = True
                if (
                    not native
                    and limit_id
                    and ev_cap_may_become_active(
                        entity_id,
                        getattr(previous, "state", None),
                        state.state,
                        control_ids=(control_id, connection_id),
                        charging_id=charging_id,
                    )
                ):
                    retain_limit(hass.states.get(limit_id))

        @callback
        def changed(event: Any) -> None:
            state = event.data["new_state"]
            retain(event.data["entity_id"], state, event.data["old_state"], state.last_updated if state else None)

        @callback
        def reported(event: Any) -> None:
            state = event.data["new_state"]
            receipt = event.data["last_reported"]
            retain(event.data["entity_id"], state, state, receipt)

        self.subscriptions.append(async_track_state_change_event(hass, sources, changed))
        if reports:
            self.subscriptions.append(async_track_state_report_event(hass, reports, reported))
        for entity_id in sources:
            retain(entity_id, hass.states.get(entity_id), None, None)

    def close(self) -> None:
        while self.subscriptions:
            self.subscriptions.pop()()


class Executor:
    """Evaluate due actions behind the planner safety gate."""

    def __init__(
        self,
        store: PlannerStore,
        *,
        hass: HomeAssistant | None = None,
        entry_data: dict[str, Any] | None = None,
        options: dict[str, Any] | None = None,
        notification_grace_until: datetime | None = None,
        entry_id: str | None = None,
        entry_title: str | None = None,
    ) -> None:
        """Initialize executor."""
        self.store = store
        self.hass = hass
        self.entry_data = entry_data or {}
        self.options = options or {}
        self.notification_grace_until = notification_grace_until
        self.entry_id = entry_id
        self.entry_title = entry_title
        self.pending_hvac_desired_state: dict[str, Any] | None = None
        self.hvac_feedback_commands: list[dict[str, Any]] = []
        self.hvac_mode_feedback = HvacModeFeedback()
        control = store.data.get("ownership", {}).get("hvac_control")
        recovery = control.get("command_confirmation") if isinstance(control, dict) else None
        if isinstance(recovery, dict):
            issued, deadline = timestamp(recovery.get("issued_at")), timestamp(recovery.get("deadline"))
            if issued is not None and deadline is not None and issued <= dt_util.utcnow() < deadline:
                phase = recovery.get("phase", "restoration" if recovery.get("restoration") else control.get("phase"))
                self.hvac_feedback_commands.append(
                    {
                        **recovery,
                        "issued_at": issued,
                        "deadline": deadline,
                        "reconciling": True,
                        "phase": phase,
                        "mode_commands": _restored_hvac_mode_commands(recovery.get("mode_commands")),
                    }
                )
        self.ev_start_blocked: Callable[[], bool] = lambda: False
        self.green_start_in_progress = False
        self.ev_command_guard: Callable[[], Callable[[], bool]] = lambda: lambda: True
        self.hvac_command_guard: Callable[[], bool] = lambda: True
        self.hvac_restore_guard: Callable[[], bool] = lambda: True
        self.current_ev_allocation_deadline: Callable[[], datetime | None] = lambda: None
        self.ev_restore_guard: Callable[[], bool] = lambda: True
        self.export_write_blocked: Callable[[], bool] = lambda: False
        self.export_cooldown_options: Callable[[], dict[str, Any]] = lambda: self.options
        self.log_dry_takeover_transition: Callable[[bool], None] = lambda _blocked: None
        self.operator_arm_confirmed: Callable[[], bool] = lambda: True
        self.ev_start_feedback_expected_until: datetime | None = None
        self.ev_start_limit_feedback: tuple[str, float] | None = None
        self._green_failures = 0
        self.ev_meter_deadline_callback: Callable[[datetime | None], None] | None = None
        self._ev_meter_start: datetime | None = None
        self._ev_meter_waiting = False
        self._session_limit: tuple[dict[str, str], float, float] | None = None
        self.ev_allocation_deadline_callback: Any = None
        self.ev_grid_reservation_persisted: Callable[[], None] | None = None
        self.ev_grid_draw_observed: Callable[[], None] | None = None
        self._provisional_ev_capacity: _ProvisionalEVCapacity | None = None
        self._ev_unload_draw: tuple[tuple[str | None, ...], NativeEVStopObservations] | None = None
        self._native_ev_signal_clocks = self._adopt_native_ev_signal_clocks()
        self._ev_safety_stop_attempted_plan_id: str | None = None
        self._plan_fallback_notification_signatures: dict[str, tuple[str, str]] = {}
        self._pending_restore_message: str | None = None
        self._restore_notification_lock = asyncio.Lock()

    def mark_pending_hvac_manual_override(self) -> bool:
        """Synchronously mark an in-flight HVAC command as user-superseded."""
        getattr(self, "hvac_feedback_commands", []).clear()
        pending = self.pending_hvac_desired_state
        if pending is None:
            return False
        pending[_PENDING_HVAC_MANUAL_OVERRIDE_KEY] = True
        return True

    def _owned_hvac_entry_data(self) -> dict[str, Any]:
        """Resolve aliases against durable ownership until the old controller releases."""
        from .daikin_memory import owned_control_data

        control = getattr(getattr(self, "store", None), "data", {}).get("ownership", {}).get("hvac_control", {})
        return owned_control_data(self.entry_data, control)

    def mark_pending_hvac_zone_manual_override(self, entity_id: str) -> bool:
        """Synchronously mark an in-flight zone command as user-superseded."""
        if entity_id:
            getattr(self, "hvac_feedback_commands", []).clear()
        pending = self.pending_hvac_desired_state
        if pending is None or not entity_id:
            return False
        entity_ids = {str(item) for item in pending.get(_PENDING_HVAC_MANUAL_ZONE_IDS_KEY, []) if str(item)}
        entity_ids.add(entity_id)
        pending[_PENDING_HVAC_MANUAL_ZONE_IDS_KEY] = sorted(
            superseded_entities(self._owned_hvac_entry_data(), entity_ids)
        )
        return True

    async def _async_dispatch_ev(
        self,
        adapter: EVChargerAdapter,
        action: PlanAction,
        guard: Callable[[], bool],
        context: DecisionContext | None,
        dispatch: _EVDispatch | None = None,
    ) -> EVCommandResult:
        """Acquire Manual under the same reservation and session guard as the amp write."""
        attempt = dispatch or _EVDispatch()
        desired = action.desired_state

        async def reserve_correction() -> bool:
            # Corrections are real Enphase restarts. Persist the Green budget
            # before sending one, even if its receipt is subsequently lost.
            if (
                desired.get("vehicle_mode") == GREEN
                and await record_adjustment_attempt(
                    self.store,
                    dt_util.utcnow(),
                    self.options["green_daily_adjustments"],
                )
                is None
            ):
                return False
            return self._ev_start_headroom_available(action, context)

        adapter.reserve_correction = reserve_correction
        if not _ev_action_wants_power(action) or desired.get("vehicle_mode") not in {GREEN, NOW}:
            attempt.may_have_dispatched = True
            return await adapter.async_execute(action)

        def dispatched() -> None:
            attempt.may_have_dispatched = True

        def vehicle_allows_charge() -> bool:
            return (
                not self.ev_start_blocked()
                and adapter.command_guard()
                and connection(state_value(self.hass, self.entry_data.get(CONF_EV_CONNECTED))) is True
                and (bool(desired.get("keep_charger_on")) or below_target(self.hass, self.entry_data, context))
            )

        refusal: dict[str, Any] = {}

        charging_id = self.entry_data.get(CONF_EV_CHARGING)

        def refused() -> bool:
            if not refusal and not desired.get("keep_charger_on"):
                refusal.update(vehicle_refusal_snapshot(state_value(self.hass, charging_id)))
            return bool(refusal)

        @callback
        def observe_refusal(event: Any) -> None:
            # Keep a refusal that changes to EVSE withholding while the
            # mode service or its separate receipt is still pending.
            state = event.data.get("new_state")
            if not refusal and state is not None and not is_restored_state(state):
                refusal.update(vehicle_refusal_snapshot(state.state))

        if update_pending(self.hass, metered_entities(self.hass, self.entry_data).get("update_status")):
            return EVCommandResult(False, "ev_charger_update_pending", {}, {})
        already_owned = bool(self.store.data.get("ev_native_mode"))
        with ExitStack() as listeners:
            if isinstance(self.hass, HomeAssistant) and charging_id and not desired.get("keep_charger_on"):
                listeners.callback(async_track_state_change_event(self.hass, [charging_id], observe_refusal))
            manual_active = await acquire_manual(
                self.hass,
                self.store,
                self.entry_data,
                desired,
                lambda: vehicle_allows_charge() and not refused() and guard() and adapter.can_prepare_limit(desired),
                dispatched,
            )
        sent = attempt.may_have_dispatched
        if not manual_active:
            if adapter.command_guard() and (refused() or sent):
                return await adapter.async_failed_handover(sent, refusal)
            return EVCommandResult(False, "ev_native_mode_unconfirmed", {}, {}, command_sent=sent)
        attempt.new_manual_baseline = not already_owned and not sent

        def restart_safe() -> bool:
            # The expected off/on events can supersede a plan generation.
            # A resumed session still needs its lease, live target and reservation.
            return (
                manual_active()
                and vehicle_allows_charge()
                and _pause_rejection_reason(self.store.data.get("control_pause"), action, dt_util.utcnow()) is None
                and self._ev_start_headroom_available(action, context)
            )

        def start_safe() -> bool:
            return vehicle_allows_charge() and guard() and manual_active()

        if desired.get("vehicle_mode") == GREEN:
            adapter.start_status_entity = charger_entities(self.hass, self.entry_data).get("update_status")
            # A slow cap write can consume the original feedback window.
            adapter.on_start_dispatch = adapter.on_start_dispatch or self._expect_ev_start_feedback
        adapter.start_guard = start_safe
        adapter.restart_guard = restart_safe
        prior_changes = None
        if desired.get("green_adjustment"):
            # A cancellation during the charger's restart leaves the write uncertain.
            prior_changes = await record_adjustment_attempt(
                self.store,
                dt_util.utcnow(),
                self.options["green_daily_adjustments"],
            )
            if prior_changes is None:
                return EVCommandResult(False, "green_adjustment_limit", {}, {}, command_sent=sent)
        assert self.hass is not None
        if prior_changes is not None and not native_limit_value_matches(
            available_state(self.hass, desired["power_limit"]["entity_id"]),
            desired["observed_amps"],
        ):
            # A driver can change the current while the reservation is being saved.
            result = EVCommandResult(False, "ev_grid_projection_stale", {}, {})
        else:
            attempt.may_have_dispatched = True
            result = await adapter.async_execute(action)
            # A definitive unsent refusal still permits full rollback if
            # refunding the adjustment fails or is cancelled.
            attempt.may_have_dispatched = sent or result.command_sent or result.power_limit_written
        if prior_changes is not None and not result.power_limit_written:
            runtime = self.store.data["ev_green_runtime"]
            await self.store.async_save_ev_setting("ev_green_runtime", {**runtime, "changes": prior_changes})
        return replace(result, command_sent=True) if sent else result

    async def _async_release_native_mode(
        self,
        command_guard: Callable[[], bool],
        stopped: EVCommandResult | None = None,
    ) -> EVCommandResult:
        """Release only this vehicle's verified Manual takeover after a safe stop."""
        result = replace(stopped) if stopped else EVCommandResult(True, "already_in_desired_state", {}, {})

        def dispatched() -> None:
            result.command_sent = True
            if result.reason == "already_in_desired_state":
                result.reason = "ev_native_mode_restored"

        try:
            restored = await native_mode(
                self.hass,
                self.store,
                charger_entities(self.hass, self.entry_data),
                acquire=False,
                key=self.entry_data.get("ev_vehicle_id") or DEDICATED,
                guard=lambda: command_guard() and self.ev_restore_guard(),
                on_dispatch=dispatched,
            )
        except Exception:
            _LOGGER.warning("Could not confirm Enphase charger mode restoration")
            restored = False
        if not restored:
            return replace(result, applied=False, reason="ev_native_mode_unconfirmed")
        return result

    async def async_release_ev_policy(
        self,
        *,
        unplugged: bool = False,
        unplugged_at: datetime | None = None,
        retained_vehicle: str | None = None,
    ) -> None:
        """Forget charger command ownership while preserving external load accounting."""
        # Capture the boundary before any I/O: a newer refusal can arrive while
        # releasing old ownership and must belong to the new connected session.
        connected_id = self.entry_data.get(CONF_EV_CONNECTED)
        connected_state = self.hass.states.get(connected_id) if self.hass and connected_id else None
        unplug_boundary = (
            unplugged_at
            or (reported_at(connected_state) if connection(getattr(connected_state, "state", None)) is False else None)
            or dt_util.utcnow()
        )
        # No commands to the outgoing vehicle after an identity or plug boundary.
        saved = self.store.data.get("ev_native_mode")
        if saved and (not retained_vehicle or saved.get("key") != retained_vehicle):
            await async_forget_native_mode(
                self.hass,
                self.store,
                saved,
                startup=not unplugged and retained_vehicle is None and getattr(self.hass, "is_running", True) is False,
            )
        if not retained_vehicle or self.store.data.get("ev_green_runtime", {}).get("key") != retained_vehicle:
            await clear_green_hold(self.store)
        previous_topology = self._owned_ev_control_topology()
        previous_ownership = self.store.data.get("ownership", {})
        ownership = {k: v for k, v in previous_ownership.items() if not k.startswith("ev_")}
        await self.store.async_save_ownership(ownership)
        self.ev_start_feedback_expected_until = None
        await self._async_end_ev_exposure()
        if unplugged or (
            self.hass is not None
            and connection(state_value(self.hass, self.entry_data.get(CONF_EV_CONNECTED))) is False
        ):
            await self._async_dismiss_notifications(
                (
                    self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID),
                    self._notification_id(_EV_INFEASIBLE_NOTIFICATION_ID),
                )
            )
            telemetry = dict(self.store.data.get("ev_telemetry", {}))
            if telemetry:
                telemetry["emergency_spend"] = 0.0
                telemetry.pop("budget_uncertain", None)
                telemetry["pending"] = {}
                telemetry.pop("last_sample", None)
                refusal = telemetry.get("vehicle_refusal", {})
                refusal_at = timestamp(refusal.get("at")) if isinstance(refusal, dict) else None
                if (telemetry.get("vehicle_suspended") or refusal) and (
                    refusal_at is None or refusal_at <= unplug_boundary
                ):
                    telemetry.update(vehicle_suspended=False, vehicle_refusal={})
                await self.store.async_save_ev_telemetry(telemetry)
            reservation = self.store.data.get("ev_grid_reservation", {})
            external = _external_ev_topology(reservation)
            needs_stop_proof = external is not None and (
                _ev_control_topology(external) != _ev_control_topology(self.entry_data)
                or max(
                    _positive_float(reservation.get("observed_load_kw")),
                    _positive_float(reservation.get("observed_limit_kw")),
                )
                > 0
            )
            if not needs_stop_proof or self.external_ev_grid_stop_confirmed():
                self._release_ev_grid_reservation()
        else:
            self._retain_external_ev_grid_reservation(
                previous_topology,
                capacity_inputs=previous_ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY),
            )
        await self.async_persist_ev_grid_reservation()

    async def async_manual_ev_charging(
        self,
        enabled: bool,
        context: DecisionContext | None,
        *,
        charge_now_until: datetime | None = None,
        charge_now_guard: Callable[[], bool] | None = None,
        charge_now_prior_deadline: datetime | None = None,
    ) -> EVCommandResult:
        """Apply an explicit EV command with shared capacity and recovery tracking."""
        return await self._async_set_ev_charging(
            enabled,
            context,
            action_id="manual_ev_start" if enabled else "manual_ev_stop",
            charging_reason="manual_start" if enabled else "manual_stop",
            charge_now_until=charge_now_until,
            charge_now_guard=charge_now_guard,
            charge_now_prior_deadline=charge_now_prior_deadline,
        )

    async def async_compensate_ev_auto_start(
        self,
        context: DecisionContext | None,
    ) -> EVCommandResult:
        """Stop an unsolicited charger auto-start through the audited EV path."""
        if _ev_safety_stop_backoff_active(
            self.store.data.get("execution_audit"),
            dt_util.utcnow(),
            limits=self.store.data.get("command_rate_limits"),
        ):
            return EVCommandResult(False, "ev_control_paused", {}, {})
        return await self._async_set_ev_charging(
            False,
            context,
            action_id="ev_auto_start_compensation",
            charging_reason="ev_auto_start_compensation",
        )

    async def _async_ev_vehicle_suspension(self, context: DecisionContext | None) -> bool:
        """Refresh only refusal evidence; do not learn or settle a telemetry interval."""
        if self.hass is None:
            return False
        from .ev import ev_charging_state, ev_vehicle_suspended

        entity = self.entry_data.get(CONF_EV_CHARGING)
        feedback = self.hass.states.get(entity) if entity else None
        raw = getattr(feedback, "state", None)
        sample = (
            sample_ev(self.hass, self.entry_data, self.options, context)
            if context is not None
            else {
                "suspension_identity": suspension_identity(self.entry_data),
                "at": dt_util.utcnow().isoformat(),
            }
        )
        sample.update(
            vehicle_suspended=ev_vehicle_suspended(raw), charging=ev_charging_state(raw), charging_feedback=raw
        )
        telemetry = self.store.data.get("ev_telemetry", {})
        evidence = vehicle_suspension_evidence(telemetry, sample)
        if evidence["vehicle_suspended"] or telemetry.get("vehicle_suspended"):
            updated = {**telemetry, **evidence}
            try:
                await self.store.async_save_ev_telemetry(updated)
            except Exception:  # noqa: BLE001 - refusal persistence must never prevent a safety stop.
                # Native Store retains a dirty generation after a failed flush;
                # keep the wait in memory too, and retry persistence next cycle.
                self.store.data["ev_telemetry"] = updated
                _LOGGER.warning("Unable to persist EV refusal evidence; retaining the wait in memory for safety")
        if context is not None:
            context.ev_evidence.update(evidence)
        return bool(evidence["vehicle_suspended"])

    async def _async_remember_ev_refusal(
        self,
        context: DecisionContext | None,
        result: EVCommandResult | None = None,
    ) -> None:
        """Persist refusal seen during confirmation even after compensation changes feedback."""
        from .ev import ev_vehicle_suspended

        post = result.post_state if result else {}
        feedback = post.get("vehicle_refusal_feedback")
        observed_at = post.get("vehicle_refusal_at") if result and result.command_sent else None
        telemetry = self.store.data.get("ev_telemetry", {})
        entity = self.entry_data.get(CONF_EV_CHARGING)
        current = getattr(self.hass.states.get(entity), "state", None) if self.hass and entity else None
        feedback = feedback or (current if ev_vehicle_suspended(current) else "SUSPENDED_EV")
        sample = {
            "suspension_identity": suspension_identity(self.entry_data),
            "at": observed_at or dt_util.utcnow().isoformat(),
            "target_soc": context.ev_target_soc_percent if context else None,
            "vehicle_suspended": True,
            "charging_feedback": feedback,
        }
        # A no-command preflight observation retains the original event and
        # unplug proof. Refusal from an actual confirmation is a fresh event.
        if not observed_at and telemetry.get("vehicle_suspended"):
            prior, _ = matching_vehicle_refusal(telemetry, sample["suspension_identity"])
            if prior:
                return
        evidence = vehicle_suspension_evidence({}, sample)
        evidence["vehicle_refusal"]["source"] = "adapter_vehicle_refusal"
        await self.store.async_save_ev_telemetry(
            {
                **telemetry,
                "version": telemetry.get("version", 1),
                **evidence,
            }
        )

    async def _async_set_ev_charging(
        self,
        enabled: bool,
        context: DecisionContext | None,
        *,
        action_id: str,
        charging_reason: str,
        charge_now_until: datetime | None = None,
        charge_now_guard: Callable[[], bool] | None = None,
        charge_now_prior_deadline: datetime | None = None,
    ) -> EVCommandResult:
        """Apply one EV command with shared capacity and recovery tracking."""
        command_guard = self.ev_command_guard()
        if not command_guard():
            return EVCommandResult(False, "ev_vehicle_policy_withheld", {}, {})
        now = dt_util.utcnow()
        action = ManualControlAction(
            action_id=action_id,
            asset=ActionAsset.EV,
            kind=ActionKind.EV_START if enabled else ActionKind.EV_STOP,
            desired_state={
                "charging_required_now": enabled,
                "charging_reason": charging_reason,
                "projected_load_kw_now": (
                    _positive_float(self.options.get(CONF_EV_CHARGE_RATE_KW)) if enabled else 0.0
                ),
            },
        )
        if charge_now_until is not None:
            action.desired_state["charge_now_until"] = charge_now_until.isoformat()
        plan_id = getattr(context, "plan_id", "manual") if context is not None else "manual"
        if self.hass is None:
            result = EVCommandResult(False, "home_assistant_unavailable", {}, {})
            await self._async_record_manual_ev_outcome(
                action,
                result,
                now,
                plan_id=plan_id,
                rejected=True,
            )
            return result
        if enabled:
            if charge_now_until is not None and (
                context is None
                or context.ev_connected is not True
                or context.current_ev_soc_percent is None
                or context.ev_target_soc_percent is None
                or context.current_ev_soc_percent >= context.ev_target_soc_percent
            ):
                result = EVCommandResult(False, "ev_charge_now_connection_or_target", {}, {})
                await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
                return result
            gate_reason = _pause_rejection_reason(
                self.store.data.get("control_pause"),
                action,
                now,
            ) or self._rate_limit_reason(action, now)
            ownership = self.store.data.get("ownership")
            if (
                gate_reason is None
                and self._has_ev_grid_reservation()
                and not (isinstance(ownership, dict) and ownership.get("ev_smart_charging_state"))
            ):
                gate_reason = "ev_recovery_stop_required"
            if gate_reason is not None:
                result = EVCommandResult(False, gate_reason, {}, {})
                await self._async_record_manual_ev_outcome(
                    action,
                    result,
                    now,
                    plan_id=plan_id,
                    rejected=True,
                )
                return result
            context_reason = self._manual_ev_grid_context_reason(context, now)
            if context_reason is not None:
                result = EVCommandResult(False, context_reason, {}, {})
                await self._async_record_manual_ev_outcome(
                    action,
                    result,
                    now,
                    plan_id=plan_id,
                    rejected=True,
                )
                return result
            capability_issues = (
                CapabilityDiscovery(
                    self.hass,
                    self.entry_data,
                    self.options,
                )
                .inspect()
                .ev.issues
            )
            if capability_issues:
                result = EVCommandResult(
                    False,
                    ",".join(capability_issues),
                    {},
                    {},
                )
                await self._async_record_manual_ev_outcome(
                    action,
                    result,
                    now,
                    plan_id=plan_id,
                    rejected=True,
                )
                return result
        ev_entry_data = self._ev_entry_data_for_action(action)
        selected_now = bool(enabled and charge_now_until and context and context.ev_evidence.get("vehicle_mode") == NOW)
        if selected_now and not ev_entry_data.get("ev_power_limit_entity"):
            result = EVCommandResult(False, "ev_power_control_unavailable", {}, {})
            await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
            return result
        if enabled and ev_entry_data.get("ev_power_limit_entity"):
            capability = power_capability(self.hass.states.get(ev_entry_data["ev_power_limit_entity"]), self.options)
            power = capability.power(float(self.options.get(CONF_EV_CHARGE_RATE_KW, 0))) if capability else 0
            if capability is None or power <= 0:
                result = EVCommandResult(False, "ev_power_control_unavailable", {}, {})
                await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
                return result
            action.desired_state["power_limit"] = {
                "entity_id": capability.entity_id,
                "value": capability.setpoint(power),
                "unit": capability.unit,
                "physical_power_kw": power,
            }
            action.desired_state["projected_load_kw_now"] = power
            if selected_now:
                assert context is not None
                action.desired_state.update(
                    vehicle_mode=NOW,
                    vehicle_key=context.ev_vehicle_id or DEDICATED,
                    observed_amps=capability.current,
                    enphase_restart=bool(context.ev_charging),
                )
        if enabled and context is not None:
            from .ev_resilience import cap_manual_fallback

            fallback_reason = cap_manual_fallback(action, context, self.options)
            if fallback_reason:
                result = EVCommandResult(False, fallback_reason, {}, {})
                await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
                return result
        if enabled:
            from .ev import ev_charging_state, ev_charging_state_proves_safe, ev_vehicle_suspended

            feedback_id = self.entry_data.get(CONF_EV_CHARGING)
            feedback = self.hass.states.get(feedback_id) if feedback_id else None
            raw_feedback = getattr(feedback, "state", None)
            telemetry = self.store.data.get("ev_telemetry", {})
            if ev_vehicle_suspended(raw_feedback) or (
                telemetry.get("vehicle_suspended")
                and feedback_id
                and not (ev_charging_state_proves_safe(raw_feedback) or ev_charging_state(raw_feedback) is True)
            ):
                if ev_vehicle_suspended(raw_feedback):
                    await self._async_remember_ev_refusal(context)
                result = EVCommandResult(False, "ev_vehicle_suspended", {}, {})
                await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id)
                return result
        manual_lease = None
        manual_cost_rate = 0.0
        manual_telemetry = settle_spending(self.store.data.get("ev_telemetry", {}), now)
        limit_manual_start = enabled and charge_now_until is None and self.options.get("ev_price_limit_enabled")
        if enabled:
            # The legacy manual start uses the first slot for both its grid
            # reservation and its price. Only Charge now overrides the tariff.
            if limit_manual_start:
                assert context is not None and context.slots
                slot = context.slots[0]
                end = slot_end(slot, int(self.options[CONF_PLANNING_INTERVAL_MINUTES]))
                if not slot.valid_at <= now < end:
                    result = EVCommandResult(False, "ev_grid_projection_stale", {}, {})
                    await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
                    return result
                action.desired_state["allocation_run_end"] = end.isoformat()
            lease_action = PlanAction(
                action.action_id,
                plan_id,
                now,
                now + timedelta(minutes=5),
                ActionAsset.EV,
                ActionKind.EV_START,
                action.desired_state,
                [],
                [],
                0,
                1,
            )
            manual_lease, manual_cost_rate, lease_reason = allocation_deadline(
                lease_action,
                self.options,
                manual_telemetry,
                now,
                context.slots[0].import_price if context is not None and context.slots else None,
            )
            if manual_lease is not None and not callable(self.ev_allocation_deadline_callback):
                lease_reason = "ev_allocation_timer_unavailable"
            if lease_reason is not None:
                result = EVCommandResult(False, lease_reason, {}, {})
                await self._async_record_manual_ev_outcome(action, result, now, plan_id=plan_id, rejected=True)
                return result
        reservation_reason, previous_reservation = self._reserve_ev_grid_capacity(action, context, now)
        if reservation_reason is not None:
            result = EVCommandResult(False, reservation_reason, {}, {})
            await self._async_record_manual_ev_outcome(
                action,
                result,
                now,
                plan_id=plan_id,
                rejected=True,
            )
            return result
        ev_entry_data = self._ev_entry_data_for_action(action)
        provisional_ownership = False
        previous_ownership = self.store.data.get("ownership", {})
        dispatch = _EVDispatch(self.ev_start_feedback_expected_until)

        def start_authorized() -> bool:
            if limit_manual_start and (manual_lease is None or dt_util.utcnow() >= manual_lease):
                return False
            if charge_now_guard is None:
                return True
            current_time = dt_util.utcnow()
            if (
                not charge_now_guard()
                or _pause_rejection_reason(self.store.data.get("control_pause"), action, current_time)
                or self._manual_ev_grid_context_reason(context, current_time) is not None
            ):
                return False
            return self._ev_start_headroom_available(action, context)

        if enabled:
            # Persist the provisional claim before the service boundary. If Home
            # Assistant stops after the charger accepts the command, startup can
            # then conservatively stop it even before ownership was recorded.
            try:
                await self.async_persist_ev_grid_reservation()
                provisional_ownership = await self._async_save_provisional_ev_ownership(action, ev_entry_data)
                await self._async_flush_provisional_state()
            except (Exception, asyncio.CancelledError) as error:
                with preserve_cancellation(error):
                    await self._async_rollback_ev_start(previous_reservation, previous_ownership)
                raise
            dispatch_at = dt_util.utcnow() if charge_now_guard is not None else now
            if not start_authorized():
                # No actuator call has been made. Release this attempt's
                # provisional capacity without changing an existing lease.
                result = EVCommandResult(False, "ev_grid_projection_stale", {}, {})
                await self._async_rollback_ev_start(previous_reservation, previous_ownership)
                await self._async_record_manual_ev_outcome(
                    action,
                    result,
                    now,
                    plan_id=plan_id,
                    rejected=True,
                    ev_entry_data=ev_entry_data,
                )
                return result
            if charge_now_guard is None and (manual_cost_rate > 0 or manual_telemetry.get("command_exposure")):
                manual_telemetry["version"] = 1
                manual_telemetry["command_exposure"] = {"at": now.isoformat(), "cost_per_hour": manual_cost_rate}
                manual_telemetry["lease_until"] = manual_lease.isoformat() if manual_lease else None
                await self.store.async_save_ev_telemetry(manual_telemetry)
                await self._async_flush_provisional_state()
            if charge_now_guard is None and callable(self.ev_allocation_deadline_callback):
                self.ev_allocation_deadline_callback(manual_lease)
            if manual_lease is not None:
                action.desired_state["charge_lease_until"] = manual_lease.isoformat()
            self._expect_ev_start_feedback()
        owned_manual_stop = bool(
            not enabled and (self._owned_ev_control_topology() is not None or isinstance(previous_reservation, dict))
        )
        saved_ev = previous_ownership.get("ev_smart_charging_state", {}) if not enabled else {}
        native_stop = "ev_power_limit_entity" in saved_ev
        if not enabled:
            self.ev_start_feedback_expected_until = None
        power_limit = action.desired_state.get("power_limit")
        limit_context = None
        limit_feedback = None
        if charge_now_guard is not None and power_limit and (value := finite(power_limit["value"])) is not None:
            limit_context = Context()
            limit_feedback = (limit_context.id, value)
        manual_adapter = EVChargerAdapter(
            self.hass,
            ev_entry_data,
            command_guard=command_guard,
            start_guard=start_authorized if charge_now_guard is not None or limit_manual_start else None,
            power_limit_context=limit_context,
            stopped_power_limit_baseline=(
                self._ev_stopped_power_limit_baseline(ev_entry_data) if limit_feedback else None
            ),
            power_options=dict(self.options),
            confirmation_timeout_seconds=float(self.options.get(CONF_EV_CONFIRMATION_TIMEOUT_SECONDS, 30)),
            confirmation_retries=int(self.options.get(CONF_EV_CONFIRMATION_RETRIES, 1)),
        )
        metered_cap_start = limit_context is not None and bool(ev_entry_data.get("ev_power_entity"))
        guarded_cap_stop = False
        if enabled and (action.desired_state.get("power_limit") or manual_lease is not None):
            manual_plan_action = PlanAction(
                action.action_id,
                plan_id,
                now,
                now + timedelta(minutes=5),
                ActionAsset.EV,
                ActionKind.EV_START,
                action.desired_state,
                [],
                [],
                0,
                1,
            )
            self.ev_start_limit_feedback = limit_feedback
            with ExitStack() as observations:
                if metered_cap_start:
                    self._observe_native_ev_adapter(observations, manual_adapter, ev_entry_data)
                try:
                    result = await self._async_dispatch_ev(
                        manual_adapter,
                        manual_plan_action,
                        start_authorized,
                        context,
                        dispatch,
                    )
                    if metered_cap_start:
                        result, guarded_cap_stop = await self._async_settle_guarded_cap_stop(manual_adapter, result)
                except (Exception, asyncio.CancelledError) as error:
                    if not dispatch.may_have_dispatched:
                        with preserve_cancellation(error):
                            await self._async_rollback_ev_start(
                                previous_reservation,
                                previous_ownership,
                                dispatch=dispatch,
                            )
                    elif charge_now_guard is not None and manual_lease is not None:
                        # Interrupted dispatch or persistence can leave an unconfirmed start.
                        self.ev_allocation_deadline_callback(
                            min(manual_lease, charge_now_prior_deadline or manual_lease),
                        )
                    raise
                finally:
                    self.ev_start_limit_feedback = None
        elif native_stop:
            with ExitStack() as observations:
                self._observe_native_ev_adapter(observations, manual_adapter, ev_entry_data)
                result = await manual_adapter.async_restore(saved_ev)
                if _ev_result_proves_safe(result):
                    result, _ = await self._async_settle_native_stop(manual_adapter, result, saved_ev)
        else:
            result = await manual_adapter.async_set_charging(enabled)
        if charge_now_guard is not None and manual_lease is not None:
            if result.applied:
                self.ev_allocation_deadline_callback(manual_lease)
            elif result.command_sent and not _ev_result_proves_safe(result):
                # An unconfirmed attempt may require recovery, but cannot extend the previous lease.
                self.ev_allocation_deadline_callback(min(manual_lease, charge_now_prior_deadline or manual_lease))
            elif result.safe_state_confirmed is True and not guarded_cap_stop:
                await self._async_end_ev_exposure(safe_stop_confirmed=True)
        if (
            charge_now_guard is not None
            and not result.applied
            and (not result.command_sent or result.rollback_succeeded is True)
        ):
            if result.command_sent:
                self.ev_start_feedback_expected_until = None
            if not guarded_cap_stop:
                await self._async_rollback_ev_start(
                    previous_reservation,
                    previous_ownership,
                    stopped=result.safe_state_confirmed is True,
                    command_sent=result.command_sent,
                    dispatch=dispatch,
                )
            if result.command_sent:
                await self._async_record_command_attempt(action, now)
            waiting = _ev_expected_refusal(result)
            if waiting or result.post_state.get("vehicle_refusal_feedback"):
                await self._async_remember_ev_refusal(context, result)
            await self._async_record_manual_ev_outcome(
                action,
                result,
                now,
                plan_id=plan_id,
                rejected=not waiting,
                ev_entry_data=ev_entry_data,
            )
            return result
        if enabled:
            self._reconcile_ev_start_feedback_expectation(result)
            if result.applied:
                self._record_meter_start(manual_adapter, context, previous_ownership, action)
            if charge_now_guard is not None and result.applied:
                # Charge Now has no emergency price charge. Close any existing
                # priced exposure only after the new command was accepted.
                telemetry = settle_spending(self.store.data.get("ev_telemetry", {}), dispatch_at)
                if telemetry.get("command_exposure"):
                    telemetry["version"] = 1
                    telemetry["command_exposure"] = {"at": dispatch_at.isoformat(), "cost_per_hour": 0}
                    await self.store.async_save_ev_telemetry(telemetry)
        if not enabled and not native_stop:
            if _ev_result_proves_safe(result):
                await self._async_end_ev_exposure(safe_stop_confirmed=True)
            result = _normalized_ev_stop_result(
                result,
                require_safe=owned_manual_stop,
            )
        if not enabled and result.applied and _ev_result_proves_safe(result):
            await clear_green_hold(self.store)
            if self.store.data.get("ev_native_mode"):
                result = await self._async_release_native_mode(command_guard, result)
        if not guarded_cap_stop:
            if not native_stop:
                self._reconcile_ev_grid_reservation(action, result, previous_reservation)
            elif not result.applied:
                self._retain_ev_grid_reservation_when_unloaded()
        await self.async_persist_ev_grid_reservation()
        if result.command_sent:
            await self._async_record_command_attempt(action, now)
        if result.reason == "ev_vehicle_suspended" or result.post_state.get("vehicle_refusal_feedback"):
            await self._async_remember_ev_refusal(context, result)
            if result.reason == "ev_vehicle_suspended" and _ev_result_proves_safe(result):
                await self._async_end_ev_exposure(safe_stop_confirmed=True)
        elif enabled and result.applied:
            from .ev import ev_charging_state_proves_active

            feedback_id = self.entry_data.get(CONF_EV_CHARGING)
            feedback = self.hass.states.get(feedback_id) if feedback_id else None
            telemetry = self.store.data.get("ev_telemetry", {})
            refusal_at = timestamp(telemetry.get("vehicle_refusal", {}).get("at"))
            charging_at = reported_at(feedback)
            if not feedback_id or (
                ev_charging_state_proves_active(getattr(feedback, "state", None))
                and (refusal_at is None or charging_at is not None and charging_at >= refusal_at)
            ):
                if telemetry.get("vehicle_suspended"):
                    await self.store.async_save_ev_telemetry(
                        {
                            **telemetry,
                            "vehicle_suspended": False,
                            "vehicle_refusal": {},
                        }
                    )
        if not result.applied and not _ev_expected_refusal(result):
            if action_id == "ev_auto_start_compensation" and result.command_sent:
                await self._async_record_ev_safety_stop_failure(now, retry_limit_reached=False)
            await self._async_pause_asset_control(
                ActionAsset.EV,
                now,
                result.reason,
                ACTION_BACKOFF_DURATION,
            )
        if enabled and (result.command_sent or result.applied) and result.rollback_succeeded is not True:
            ownership = dict(self.store.data.get("ownership", {}))
            ownership.setdefault("ev_smart_charging_state", result.pre_state)
            ownership.setdefault(
                _EV_COMMAND_ENTITY_OWNERSHIP_KEY,
                _ev_command_entity_for_action(action, ev_entry_data),
            )
            ownership.setdefault(
                _EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY,
                _ev_control_topology(ev_entry_data),
            )
            ownership.setdefault(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, self._ev_capacity_inputs(ev_entry_data))
            await self.store.async_save_ownership(ownership)
        elif not enabled and _ev_result_proves_safe(result) and result.applied:
            if not native_stop:
                await self._async_end_ev_exposure(safe_stop_confirmed=True)
                ownership = dict(self.store.data.get("ownership", {}))
                for key in _EV_OWNERSHIP_KEYS:
                    ownership.pop(key, None)
                await self.store.async_save_ownership(ownership)
            await self.async_resolve_restore_notifications("ev")
        elif enabled and provisional_ownership and not self._has_ev_grid_reservation():
            await self._async_clear_provisional_ev_ownership()
        if enabled and result.applied:
            await self._async_dismiss_plan_fallback_notification(self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID))
        if action_id == "ev_auto_start_compensation" and result.applied and result.command_sent:
            await self._async_notify_ev_interrupted("ev_auto_start_compensation")
        await self._async_record_manual_ev_outcome(
            action,
            result,
            now,
            plan_id=plan_id,
            ev_entry_data=ev_entry_data,
        )
        return result

    async def _async_record_manual_ev_outcome(
        self,
        action: ControlAction,
        result: EVCommandResult,
        now: datetime,
        *,
        plan_id: str,
        rejected: bool = False,
        ev_entry_data: dict[str, Any] | None = None,
    ) -> None:
        """Persist one explicit EV command outcome through the normal audit path."""
        no_change = result.reason == "already_in_desired_state" or _ev_expected_refusal(result)
        outcome_result = (
            OutcomeResult.SKIPPED
            if no_change
            else OutcomeResult.REJECTED
            if rejected or (not result.applied and not result.command_sent)
            else OutcomeResult.APPLIED
            if result.applied
            else OutcomeResult.FAILED
        )
        await self.store.async_add_outcome(
            self._action_outcome(
                action,
                now,
                result=outcome_result,
                reason=result.reason,
                pre_state=result.pre_state,
                post_state=result.post_state,
                plan_id=plan_id,
                ev_entry_data=ev_entry_data,
                command_sent=result.command_sent,
            )
        )

    def _manual_ev_grid_context_reason(
        self,
        context: DecisionContext | None,
        now: datetime,
    ) -> str | None:
        """Reject manual starts unless their grid evidence is current and safe."""
        if context is None or not context.slots:
            return "ev_grid_projection_unavailable"
        projected_import_kw, _projected_export_kw = _projected_grid_flows_kw(context.slots[0])
        if projected_import_kw is None:
            return "ev_grid_projection_unavailable"
        if getattr(context, "input_health", None) not in {
            InputHealth.HEALTHY,
            InputHealth.DEGRADED,
        }:
            return "ev_grid_projection_unsafe"
        created_at = getattr(context, "created_at", None)
        if not isinstance(created_at, datetime) or created_at.tzinfo is None:
            return "ev_grid_projection_stale"
        decision_ttl_minutes = max(
            int(self.options.get(CONF_PLANNING_INTERVAL_MINUTES, 5)),
            1,
        )
        age = now - created_at
        if age < timedelta(0) or age > timedelta(minutes=decision_ttl_minutes):
            return "ev_grid_projection_stale"
        return None

    async def async_evaluate(
        self,
        plan: EnergyPlan,
        context: DecisionContext | None = None,
        *,
        plan_is_current: Callable[[], bool] | None = None,
    ) -> PlanAction | None:
        """Dispatch the plan, prioritising EV renewals and stopping any unfunded continuation."""
        command_guard = self.ev_command_guard()
        if not command_guard():
            plan = replace(plan, actions=[a for a in plan.actions if a.asset != ActionAsset.EV])
        action = plan.next_action
        if plan.decision_audit.get("source") == "ai" or action is not None and AI_END in action.desired_state:
            context = self._dispatch_context_at(context, dt_util.utcnow())
        ownership = self.store.data.get("ownership")
        continuing = isinstance(ownership, dict) and bool(ownership.get("ev_smart_charging_state"))
        safety_stop = self._owned_ev_safety_stop(plan, context)
        renewal = None
        if safety_stop is not None and self._ev_safety_stop_attempted_plan_id != plan.plan_id:
            if safety_stop.desired_state.get("charging_reason") == _EV_PREMIUM_LEASE_MISSING:
                now = dt_util.utcnow()
                renewal = next(
                    (
                        candidate
                        for candidate in plan.actions
                        if candidate.asset == ActionAsset.EV
                        and _ev_action_wants_power(candidate)
                        and _inside_execution_window(candidate, now)
                    ),
                    None,
                )
            if renewal is None:
                await self._async_execute_owned_ev_stop(plan, context, safety_stop)
                if (
                    action is None
                    or action.asset == ActionAsset.EV
                    or (plan_is_current is not None and not plan_is_current())
                ):
                    return None
        # A proposed renewal grants no authority. Even an ordinary
        # continuation can cross into a premium interval while saving.
        try:
            if renewal is not None:
                await self._async_evaluate_action(
                    replace(plan, actions=[renewal]),
                    context,
                    command_guard,
                    plan_is_current,
                )
                return renewal
            return await self._async_evaluate_action(plan, context, command_guard, plan_is_current)
        finally:
            if (
                continuing
                and self.options.get("ev_price_limit_enabled")
                and self._ev_safety_stop_attempted_plan_id != plan.plan_id
                and any(a.asset == ActionAsset.EV and _ev_action_wants_power(a) for a in plan.actions)
            ):
                with preserve_cancellation(sys.exception()):
                    if stop := self._owned_ev_safety_stop(plan, context):
                        await self._async_execute_owned_ev_stop(plan, context, stop)

    async def _async_execute_owned_ev_stop(
        self,
        plan: EnergyPlan,
        context: DecisionContext | None,
        stop: PlanAction,
    ) -> None:
        """Attempt one owned stop per plan, independent of acquisition authority."""
        self._ev_safety_stop_attempted_plan_id = plan.plan_id
        await self.async_evaluate(replace(plan, actions=[stop]), context)

    async def _async_evaluate_action(
        self,
        plan: EnergyPlan,
        context: DecisionContext | None,
        command_guard: Callable[[], bool],
        plan_is_current: Callable[[], bool] | None,
    ) -> PlanAction | None:
        """Run the selected action through its complete execution and audit path."""

        def plan_dispatch_rejection() -> str | None:
            if plan_is_current is not None and not plan_is_current():
                return _PLAN_SUPERSEDED_BEFORE_DISPATCH
            return None

        def action_dispatch_rejection(candidate: PlanAction) -> str | None:
            current = dt_util.utcnow()
            if not _inside_execution_window(candidate, current):
                return "action_outside_execution_window"
            return (
                plan_dispatch_rejection()
                or ai_acquisition_rejection(candidate, current, self.options)
                or self._ai_live_safety_rejection(candidate)
                or self._control_rejection_reason(candidate, current)
            )

        action = plan.next_action
        if (
            self._ev_meter_waiting
            and action is not None
            and action.asset == ActionAsset.EV
            and _ev_action_wants_power(action)
        ):
            return None
        if not self.hvac_command_guard():
            if action is not None and action.asset == ActionAsset.DAIKIN:
                # The coordinator will evaluate the remaining actions. Do
                # not retarget this evaluation after its lead action changed.
                return None
            plan = replace(
                plan, actions=[candidate for candidate in plan.actions if candidate.asset != ActionAsset.DAIKIN]
            )
        now = dt_util.utcnow()
        due_hvac_releases = [
            candidate
            for candidate in plan.actions
            if candidate.asset == ActionAsset.DAIKIN
            and candidate.kind == ActionKind.RELEASE_HVAC
            and candidate.execute_not_before <= now <= candidate.execute_not_after
        ]
        if due_hvac_releases:
            action = min(due_hvac_releases, key=lambda candidate: candidate.execute_not_before)
        else:
            due_hvac_continuation = next(
                (
                    candidate
                    for candidate in plan.actions
                    if candidate.asset == ActionAsset.DAIKIN
                    and candidate.desired_state.get("phase") in {"preconditioning", "pre_peak_coast", "peak_coast"}
                    and _inside_execution_window(candidate, now)
                ),
                None,
            )
            has_hvac_ownership = bool(dict(self.store.data.get("ownership", {})).get("hvac_control"))
            if due_hvac_continuation is not None and has_hvac_ownership:
                continuation_block = self._control_rejection_reason(due_hvac_continuation, now)
                if self._rejection_reason(plan) is None and continuation_block is not None:
                    try:
                        await self._async_reject_live_dry_takeover(due_hvac_continuation, now, plan.plan_id)
                    finally:
                        with preserve_cancellation(sys.exception()):
                            if self.hvac_command_guard():
                                await self.async_release_hvac_control(
                                    f"hvac_continuation_blocked_{continuation_block}",
                                    plan_id=plan.plan_id,
                                )
                    return due_hvac_continuation
        if action is None:
            return None

        vehicle_suspended = (
            await self._async_ev_vehicle_suspension(context) if action.asset == ActionAsset.EV else False
        )
        if vehicle_suspended and _ev_action_wants_power(action) and not action.desired_state.get("keep_charger_on"):
            desired = {
                **action.desired_state,
                "charging_required_now": False,
                "charging_reason": "ev_vehicle_suspended",
                "projected_load_kw_now": 0.0,
            }
            desired.pop("power_limit", None)
            action = replace(action, kind=ActionKind.EV_STOP, desired_state=desired)
        safety_ev_stop = _ev_action_is_safety_stop(action)
        owned_safety_stop = _ev_action_is_owned_safety_stop(action)
        if not owned_safety_stop and not _inside_execution_window(action, now):
            return None
        if action.asset == ActionAsset.DAIKIN and action.kind == ActionKind.RELEASE_HVAC:
            if action.desired_state.get(HVAC_DRY_RELEASE_DURING_OFF_START) is True and self._dry_off_start_finished():
                await self.store.async_add_outcome(
                    self._action_outcome(
                        action,
                        now,
                        result=OutcomeResult.SKIPPED,
                        reason="hvac_off_start_confirmed",
                        plan_id=plan.plan_id,
                        pre_state={},
                        post_state={},
                        command_sent=False,
                    )
                )
                return action
            await self.async_release_hvac_control(
                str(action.desired_state.get("release_reason") or "planned_hvac_release"),
                plan_id=plan.plan_id,
                action=action,
            )
            return action
        # Dry run is an intentional observation mode, not a safety rejection.
        # Keep plan-level constraint findings on the plan itself and emit one
        # unambiguous skipped action outcome here. Planner-owned safety stops
        # remain executable because explicit manual controls can create
        # ownership while automated planning is disabled or in dry-run.
        if not owned_safety_stop and (plan.mode == PlannerMode.DRY_RUN or bool(self.options.get("dry_run", False))):
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=OutcomeResult.SKIPPED,
                    reason="dry_run",
                    pre_state={},
                    post_state={},
                    plan_id=plan.plan_id,
                )
            )
            return None
        if AI_CONTINUATION in action.desired_state and not safety_ev_stop:

            def continuing_is_safe() -> bool:
                at = dt_util.utcnow()
                return bool(
                    plan_is_current is not None
                    and plan_is_current()
                    and at < action.execute_not_after
                    and self._ai_live_safety_rejection(action) is None
                    and self._control_rejection_reason(action, at) is None
                    and (action.asset != ActionAsset.DAIKIN or self._ai_hvac_grid_available(context, at))
                    and (action.asset != ActionAsset.EV or self._ev_start_headroom_available(action, context))
                )

            kept = await async_continue_end(self, action, now=dt_util.utcnow, current=continuing_is_safe)
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=OutcomeResult.SKIPPED if kept else OutcomeResult.REJECTED,
                    reason="ai_control_continued" if kept else "ai_control_continuation_unverified",
                    pre_state={},
                    post_state={},
                    plan_id=plan.plan_id,
                    command_sent=False,
                )
            )
            return action
        if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
            await self.async_execute_export_limit(
                action,
                now,
                plan_id=plan.plan_id,
                dispatch_guard=plan_dispatch_rejection,
            )
            return None
        if action.asset == ActionAsset.DAIKIN:
            if await self._async_reject_live_dry_takeover(action, now, plan.plan_id):
                return None
            if action.desired_state.get("hvac_mode") not in {None, "off"}:
                await self.async_reconcile_hvac_cycle()
                if await self._async_reject_live_dry_takeover(action, now, plan.plan_id):
                    return None
            if self._hvac_cycle_active(action.desired_state.get("hvac_mode"), now):
                await self.store.async_add_outcome(
                    self._action_outcome(
                        action,
                        now,
                        result=OutcomeResult.REJECTED,
                        reason="hvac_min_cycle_active",
                        pre_state={},
                        post_state={},
                        plan_id=plan.plan_id,
                    )
                )
                return None
        ownership = self._ownership_from_store()
        if context is not None and self.options and not safety_ev_stop:
            validation_context = context
            if action.asset == ActionAsset.DAIKIN:
                entity = self.entry_data.get(CONF_DAIKIN_CLIMATE)
                live = self.hass.states.get(entity) if self.hass is not None and entity else None
                cycle = self.store.data.get("hvac_cycle", {})
                validation_context = replace(
                    context,
                    hvac_cycle=cycle if cycle.get("entity_id") == entity else {},
                    hvac_control=dict(self.store.data.get("ownership", {}).get("hvac_control", {})),
                    current_hvac_mode=live.state if live is not None else context.current_hvac_mode,
                )
            violations = ConstraintValidator(self.options).validate_action(
                validation_context,
                plan,
                action,
                now=now,
                ownership=ownership,
            )
            if violations:
                await self.store.async_add_outcome(
                    self._action_outcome(
                        action,
                        now,
                        result=OutcomeResult.REJECTED,
                        reason=",".join(violations),
                        pre_state={},
                        post_state={},
                        plan_id=plan.plan_id,
                    )
                )
                return None
        if self.hass is not None:
            await self._async_notify_ev_infeasible(action)
            capability_entry_data = (
                self._ev_entry_data_for_action(action) if action.asset == ActionAsset.EV else self.entry_data
            )
            capability = (
                CapabilityDiscovery(
                    self.hass,
                    capability_entry_data,
                    self.options,
                    hvac_desired_state=action.desired_state if action.asset == ActionAsset.DAIKIN else None,
                )
                .inspect()
                .for_asset(action.asset)
            )
            capability_issues = list(capability.issues)
            keep_on_action = bool(action.asset == ActionAsset.EV and action.desired_state.get("keep_charger_on"))
            if safety_ev_stop or keep_on_action:
                capability_issues = [issue for issue in capability_issues if not issue.startswith("ev_start_control_")]
            if safety_ev_stop:
                capability_issues = [issue for issue in capability_issues if not issue.startswith("ev_power_")]
            if keep_on_action:
                persistent_control = capability.details.get(
                    "persistent_control",
                    {},
                )
                if persistent_control.get("stateful") is not True:
                    capability_issues.append("ev_keep_on_requires_stateful_control")
                elif persistent_control.get("available") is not True:
                    capability_issues.append("ev_keep_on_control_unavailable")
            if capability_issues:
                await self._async_record_capability_refusal(action, now, plan.plan_id, capability_issues)
                return None
        reason = self._rejection_reason(plan)
        if safety_ev_stop and reason == "input_health_degraded":
            reason = None
        elif owned_safety_stop and reason == "planner_disabled":
            reason = None
        conflict_reason = self._observed_conflict_reason(action, now)
        if reason is None and conflict_reason is not None:
            await self._async_pause_asset_control(action.asset, now, conflict_reason, CONFLICT_DETECTION_WINDOW)
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=OutcomeResult.REJECTED,
                    reason=conflict_reason,
                    pre_state={},
                    post_state={},
                    plan_id=plan.plan_id,
                )
            )
            return None
        hvac_continuation = bool(
            action.asset == ActionAsset.DAIKIN
            and action.desired_state.get("phase") in {"preconditioning", "pre_peak_coast", "peak_coast"}
            and dict(self.store.data.get("ownership", {})).get("hvac_control")
        )
        control_reason = self._control_rejection_reason(action, now)
        if reason is None and control_reason is not None:
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=OutcomeResult.REJECTED,
                    reason=control_reason,
                    pre_state={},
                    post_state={},
                    plan_id=plan.plan_id,
                )
            )
            return None
        rate_limit_reason = (
            None if _ev_action_is_safety_stop(action) or hvac_continuation else self._rate_limit_reason(action, now)
        )
        if reason is None and rate_limit_reason is not None:
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=OutcomeResult.REJECTED,
                    reason=rate_limit_reason,
                    pre_state={},
                    post_state={},
                    plan_id=plan.plan_id,
                )
            )
            return None
        if reason is None and safety_ev_stop and not owned_safety_stop:
            reason = action_dispatch_rejection(action)
        if (
            reason is None
            and not owned_safety_stop
            and (AI_END in action.desired_state or has_ai_end(self.store.data.get("ownership", {}), action.asset))
        ):
            reason = action_dispatch_rejection(action)
            if reason is None and not await async_reserve_end(self, action, now):
                reason = "ai_control_window_reserved"
        if reason is None and action.asset == ActionAsset.EV and self.hass is not None:
            hass = self.hass
            wants_power = _ev_action_wants_power(action)
            ev_entry_data = self._ev_entry_data_for_action(action)
            ev_start_rejection: str | None = None

            def start_authorized() -> bool:
                nonlocal ev_start_rejection
                ev_start_rejection = (
                    "ev_start_superseded" if self.ev_start_blocked() else action_dispatch_rejection(action)
                )
                if ev_start_rejection is None and EV_CONTROL_STILL_ON in action.hard_constraints:
                    charger = ev_charger_control_entity(ev_entry_data)
                    if charger and getattr(hass.states.get(charger), "state", None) == "off":
                        ev_start_rejection = "ev_continuation_requires_start_comparison"
                if ev_start_rejection is None and AI_END in action.desired_state:
                    at = dt_util.utcnow()
                    price = self._dispatch_import_price(context, at)
                    if price_stop_required(
                        self.options,
                        settle_spending(self.store.data.get("ev_telemetry", {}), at),
                        price,
                        lease_at=at,
                    ):
                        ev_start_rejection = "ai_ev_price_authority_missing"
                return ev_start_rejection is None and self._ev_start_headroom_available(action, context)

            start_guard = (
                start_authorized
                if wants_power
                and (
                    plan_is_current is not None
                    or AI_END in action.desired_state
                    or "allocation_run_end" in action.desired_state
                    or EV_CONTROL_STILL_ON in action.hard_constraints
                )
                else None
            )
            telemetry = settle_spending(self.store.data.get("ev_telemetry", {}), now)
            telemetry.setdefault("version", 1)
            lease_deadline, cost_rate, lease_reason = (None, 0.0, None)
            if wants_power:
                if AI_END in action.desired_state or self.options.get("ev_price_limit_enabled"):
                    context = self._dispatch_context_at(context, dt_util.utcnow())
                lease_deadline, cost_rate, lease_reason = allocation_deadline(
                    action,
                    self.options,
                    telemetry,
                    now,
                    context.slots[0].import_price if context is not None and context.slots else None,
                )
                if lease_deadline is not None and not callable(self.ev_allocation_deadline_callback):
                    lease_reason = "ev_allocation_timer_unavailable"
                if lease_reason is not None:
                    await async_discard_unsent_end(self, action, now)
                    await self.store.async_add_outcome(
                        self._action_outcome(
                            action,
                            now,
                            result=OutcomeResult.REJECTED,
                            reason=lease_reason,
                            pre_state={},
                            post_state={},
                            plan_id=plan.plan_id,
                        )
                    )
                    return None
            prior_deadline = self.current_ev_allocation_deadline()

            def retain_bounded_recovery() -> None:
                if (
                    lease_deadline is not None
                    and (prior_deadline is None or lease_deadline < prior_deadline)
                    and callable(self.ev_allocation_deadline_callback)
                ):
                    self.ev_allocation_deadline_callback(lease_deadline)

            reservation_reason, previous_reservation = self._reserve_ev_grid_capacity(action, context, now)
            if reservation_reason is not None:
                await async_discard_unsent_end(self, action, now)
                await self.store.async_add_outcome(
                    self._action_outcome(
                        action,
                        now,
                        result=OutcomeResult.REJECTED,
                        reason=reservation_reason,
                        pre_state={},
                        post_state={},
                        plan_id=plan.plan_id,
                    )
                )
                return None
            ev_provisional_ownership = False
            ev_preparation_rejection = None
            dispatch = _EVDispatch()
            if wants_power:
                # The device call below is a crash boundary. Persist possible
                # load first so a restart cannot forget an accepted EV start.
                previous_ownership = self.store.data.get("ownership", {})
                previous_spending = None
                try:
                    await self.async_persist_ev_grid_reservation()
                    ev_provisional_ownership = await self._async_save_provisional_ev_ownership(action, ev_entry_data)
                    if cost_rate > 0 or telemetry.get("command_exposure"):
                        previous_spending = self.store.data.get("ev_telemetry", {})
                        telemetry["command_exposure"] = {"at": now.isoformat(), "cost_per_hour": cost_rate}
                        telemetry["lease_until"] = lease_deadline.isoformat() if lease_deadline else None
                        await self.store.async_save_ev_telemetry(telemetry)
                    await self._async_flush_provisional_state()
                except (Exception, asyncio.CancelledError) as error:
                    with preserve_cancellation(error):
                        await self._async_rollback_ev_start(
                            previous_reservation,
                            previous_ownership,
                            previous_spending=previous_spending,
                        )
                        await async_discard_unsent_end(self, action, now)
                    raise
                if start_guard is not None and not start_guard():
                    ev_preparation_rejection = ev_start_rejection or "ev_grid_projection_stale"
                dispatch.previous_expected_start = self.ev_start_feedback_expected_until
                if ev_preparation_rejection is None:
                    if start_guard is None and callable(self.ev_allocation_deadline_callback):
                        self.ev_allocation_deadline_callback(lease_deadline)
                    if lease_deadline is not None:
                        action.desired_state["charge_lease_until"] = lease_deadline.isoformat()
                    self._expect_ev_start_feedback()
            else:
                self.ev_start_feedback_expected_until = None
            saved_ev = (
                self.store.data.get("ownership", {}).get("ev_smart_charging_state", {}) if not wants_power else {}
            )
            native_stop = "ev_power_limit_entity" in saved_ev
            guarded_rollback = False
            start_dispatched_at: datetime | None = None
            start_comparison = action.desired_state.get("start_comparison") if wants_power else None

            def mark_start_dispatched() -> None:
                nonlocal start_dispatched_at
                if start_dispatched_at is None:
                    start_dispatched_at = dt_util.utcnow()
                    pending = self._action_outcome(
                        action,
                        now,
                        result=OutcomeResult.PENDING,
                        reason="ev_start_dispatched",
                        pre_state={},
                        post_state={},
                        plan_id=plan.plan_id,
                        ev_entry_data=ev_entry_data,
                        command_sent=True,
                        ev_start_dispatched_at=start_dispatched_at,
                    )
                    pending.desired_state = {
                        "charging_required_now": True,
                        "start_comparison": start_comparison,
                    }
                    self.store.record_ev_start_dispatch(pending)
                    hass.async_create_task(self._async_flush_ev_start_audit(), "energy_planner_ev_start_audit")

            if native_stop:
                action.desired_state["restore_power_limit"] = saved_ev["ev_power_limit_entity"]
                action.desired_state["restore_power_limit_unit"] = saved_ev.get("ev_power_limit_unit")
            if ev_preparation_rejection is not None:
                ev_result = EVCommandResult(False, ev_preparation_rejection, {}, {})
            else:
                limit_context = None
                if start_guard is not None and (limit := action.desired_state.get("power_limit")):
                    if (value := finite(limit.get("value"))) is not None:
                        limit_context = Context()
                        self.ev_start_limit_feedback = (limit_context.id, value)
                        self.green_start_in_progress = action.desired_state.get("vehicle_mode") == GREEN
                metered_cap_start = limit_context is not None and bool(ev_entry_data.get("ev_power_entity"))
                with ExitStack() as observations:
                    ev_adapter = EVChargerAdapter(
                        self.hass,
                        ev_entry_data,
                        command_guard=command_guard,
                        start_guard=start_guard,
                        power_limit_context=limit_context,
                        stopped_power_limit_baseline=(
                            self._ev_stopped_power_limit_baseline(ev_entry_data) if limit_context else None
                        ),
                        power_options=dict(self.options),
                        confirmation_timeout_seconds=float(self.options.get(CONF_EV_CONFIRMATION_TIMEOUT_SECONDS, 30)),
                        confirmation_retries=int(self.options.get(CONF_EV_CONFIRMATION_RETRIES, 1)),
                        on_start_dispatch=mark_start_dispatched if start_comparison else None,
                    )
                    if native_stop or metered_cap_start:
                        self._observe_native_ev_adapter(observations, ev_adapter, ev_entry_data)
                    try:
                        ev_result = await self._async_dispatch_ev(
                            ev_adapter,
                            action,
                            start_authorized,
                            context,
                            dispatch,
                        )
                        if native_stop and _ev_result_proves_safe(ev_result):
                            ev_result, _ = await self._async_settle_native_stop(ev_adapter, ev_result, saved_ev)
                        elif metered_cap_start:
                            ev_result, guarded_rollback = await self._async_settle_guarded_cap_stop(
                                ev_adapter,
                                ev_result,
                            )
                    except (Exception, asyncio.CancelledError) as error:
                        if wants_power and not dispatch.may_have_dispatched:
                            with preserve_cancellation(error):
                                await self._async_rollback_ev_start(
                                    previous_reservation,
                                    previous_ownership,
                                    previous_spending=previous_spending,
                                    dispatch=dispatch,
                                )
                                await async_discard_unsent_end(self, action, now)
                        elif start_guard is not None:
                            # Dispatch may already have happened when execution is interrupted.
                            retain_bounded_recovery()
                        if start_dispatched_at is not None:
                            with preserve_cancellation(sys.exception()):
                                await self.store.async_add_outcome(
                                    self._action_outcome(
                                        action,
                                        now,
                                        result=OutcomeResult.FAILED,
                                        reason="ev_start_confirmation_interrupted",
                                        pre_state={},
                                        post_state={},
                                        plan_id=plan.plan_id,
                                        ev_entry_data=ev_entry_data,
                                        command_sent=True,
                                        ev_start_dispatched_at=start_dispatched_at,
                                    )
                                )
                        raise
                    finally:
                        if limit_context is not None:
                            self.ev_start_limit_feedback = None
                            self.green_start_in_progress = False
            if ev_start_rejection is not None and ev_result.reason == "ev_grid_projection_stale":
                ev_result = replace(ev_result, reason=ev_start_rejection)
            if start_guard is not None and not ev_result.applied and not guarded_rollback:
                stopped = ev_result.safe_state_confirmed is True
                if not ev_result.command_sent or ev_result.rollback_succeeded is True:
                    if stopped:
                        self.ev_start_feedback_expected_until = None
                    elif ev_result.command_sent:
                        self.ev_start_feedback_expected_until = dispatch.previous_expected_start
                    await self._async_rollback_ev_start(
                        previous_reservation,
                        previous_ownership,
                        stopped=stopped,
                        command_sent=ev_result.command_sent,
                        previous_spending=None if stopped else previous_spending,
                        dispatch=dispatch,
                    )
                    guarded_rollback = True
                    if not ev_result.command_sent:
                        await async_discard_unsent_end(self, action, now)
                if stopped:
                    await self._async_end_ev_exposure(safe_stop_confirmed=True)
                if not ev_result.command_sent and (
                    ev_start_rejection is not None
                    or ev_result.reason
                    in {
                        "ev_grid_projection_stale",
                        "ev_allocation_expired",
                        "ev_charger_update_pending",
                    }
                    or action.desired_state.get("vehicle_mode") in {GREEN, NOW}
                    and ev_result.reason
                    in {
                        "ev_native_mode_unconfirmed",
                        "green_adjustment_limit",
                        "ev_not_connected",
                        "ev_connected_state_unavailable",
                    }
                ):
                    await self.store.async_add_outcome(
                        self._action_outcome(
                            action,
                            now,
                            result=OutcomeResult.REJECTED,
                            reason=ev_result.reason,
                            pre_state=ev_result.pre_state,
                            post_state=ev_result.post_state,
                            plan_id=plan.plan_id,
                            ev_entry_data=ev_entry_data,
                            command_sent=False,
                        )
                    )
                    return action
            if start_guard is not None and not guarded_rollback:
                if not ev_result.applied:
                    retain_bounded_recovery()
                elif callable(self.ev_allocation_deadline_callback):
                    self.ev_allocation_deadline_callback(lease_deadline)
            if wants_power and not guarded_rollback:
                self._reconcile_ev_start_feedback_expectation(ev_result)
                if ev_result.applied:
                    self._record_meter_start(ev_adapter, context, previous_ownership, action)
            # Consume the adapter's confirmation before yielding to notification
            # or ledger I/O. Later power events must supersede this evidence.
            if not guarded_rollback and not native_stop:
                self._reconcile_ev_grid_reservation(action, ev_result, previous_reservation)
            elif native_stop and not ev_result.applied:
                self._retain_ev_grid_reservation_when_unloaded()
            vehicle_declined = _ev_expected_refusal(ev_result)
            if ev_result.reason == "ev_vehicle_suspended" or ev_result.post_state.get("vehicle_refusal_feedback"):
                await self._async_remember_ev_refusal(context, ev_result)
                if ev_result.reason == "ev_vehicle_suspended" and _ev_result_proves_safe(ev_result):
                    await self._async_end_ev_exposure(safe_stop_confirmed=True)
            no_change = ev_result.reason == "already_in_desired_state" or vehicle_declined
            safe_stop_confirmed = _ev_result_proves_safe(ev_result)
            if not _ev_action_wants_power(action) and safe_stop_confirmed:
                if not native_stop:
                    await self._async_end_ev_exposure(safe_stop_confirmed=True)
                if ev_result.applied:
                    await self.async_resolve_restore_notifications("ev")

            stored_ownership = self.store.data.get("ownership")
            planner_owned_stop = bool(
                safety_ev_stop
                and (
                    owned_safety_stop
                    or isinstance(previous_reservation, dict)
                    or (
                        isinstance(stored_ownership, dict)
                        and bool(
                            stored_ownership.get("ev_smart_charging_state")
                            or stored_ownership.get(_EV_COMMAND_ENTITY_OWNERSHIP_KEY)
                            or stored_ownership.get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
                        )
                    )
                )
            )
            action_applied = safe_stop_confirmed if planner_owned_stop and not native_stop else ev_result.applied
            if action_applied and (action.desired_state.get("vehicle_mode") or self.store.data.get("ev_green_runtime")):
                await record_current(
                    self.store,
                    action.desired_state,
                    ev_result.limit_confirmed_at or dt_util.utcnow(),
                    self.options,
                )
            if action_applied and safe_stop_confirmed and self.store.data.get("ev_native_mode"):
                ev_result = await self._async_release_native_mode(command_guard, ev_result)
                action_applied = ev_result.reason != "ev_native_mode_unconfirmed"
                no_change = ev_result.reason == "already_in_desired_state"
            if not vehicle_declined and action.desired_state.get("vehicle_mode") in {GREEN, NOW}:
                await self._async_green_feedback(action, action_applied, ev_result.reason)
            if action_applied and _ev_action_wants_power(action):
                await self._async_dismiss_plan_fallback_notification(
                    self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID)
                )
            if (
                action_applied
                and (
                    owned_safety_stop
                    or action.desired_state.get("charging_reason") == "ev_load_fallback_capacity_pause"
                )
                and action.desired_state.get("charging_reason")
                not in {
                    "ev_charge_now_target_reached",
                    "ev_target_reached",
                    "ev_vehicle_suspended",
                }
            ):
                await self._async_notify_ev_interrupted(str(action.desired_state.get("charging_reason")))
            result_reason = (
                "ev_stop_not_confirmed"
                if planner_owned_stop and ev_result.applied and not safe_stop_confirmed
                else "ev_safe_stop_compensated"
                if (
                    ev_result.reason != "ev_native_mode_unconfirmed"
                    and planner_owned_stop
                    and not native_stop
                    and safe_stop_confirmed
                    and not ev_result.applied
                )
                else ev_result.reason
            )
            if ev_result.command_sent:
                await self._async_record_command_attempt(action, now)
            if not action_applied and not vehicle_declined and (ev_start_rejection is None or not guarded_rollback):
                pause_duration = ACTION_BACKOFF_DURATION
                stop_unconfirmed = not safe_stop_confirmed
                retry_limit_reached = (
                    planner_owned_stop
                    and stop_unconfirmed
                    and _ev_safety_stop_attempt_limit_reached(
                        self.store.data.get("execution_audit"),
                        now,
                        additional_failures=1,
                    )
                )
                if stop_unconfirmed and (planner_owned_stop or (safety_ev_stop and ev_result.command_sent)):
                    await self._async_record_ev_safety_stop_failure(
                        now,
                        retry_limit_reached=retry_limit_reached,
                    )
                if retry_limit_reached:
                    # Persist the full retry window independently of the
                    # bounded audit list. Otherwise repeated rejected plans can
                    # evict the failures and resume device commands too early.
                    pause_duration = EV_SAFETY_STOP_RETRY_WINDOW
                await self._async_pause_asset_control(
                    action.asset,
                    now,
                    result_reason,
                    pause_duration,
                    safety_stop_failure=planner_owned_stop and stop_unconfirmed,
                )
            if planner_owned_stop and not action_applied and self.entry_id:
                # Let another controllable EV shed load after this claimant
                # failed, while retaining this entry's uncertain reservation.
                self._clear_ev_grid_shedding_claim(self.entry_id)
            await self.async_persist_ev_grid_reservation()
            if action_applied and planner_owned_stop and not native_stop:
                ownership_data = dict(self.store.data.get("ownership", {}))
                for key in _EV_OWNERSHIP_KEYS:
                    ownership_data.pop(key, None)
                await self.store.async_save_ownership(ownership_data)
            charger_state_may_still_be_owned = (
                _ev_action_wants_power(action)
                and (
                    bool(
                        getattr(
                            ev_result,
                            "command_sent",
                            ev_result.applied and not no_change,
                        )
                    )
                    or action_applied
                )
                and ev_result.rollback_succeeded is not True
                and not (action_applied and planner_owned_stop)
            )
            if charger_state_may_still_be_owned:
                ownership_data = dict(self.store.data.get("ownership", {}))
                if "ev_smart_charging_state" not in ownership_data:
                    ownership_data["ev_smart_charging_state"] = ev_result.pre_state
                    ownership_data[_EV_COMMAND_ENTITY_OWNERSHIP_KEY] = _ev_command_entity_for_action(
                        action,
                        ev_entry_data,
                    )
                    ownership_data[_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY] = _ev_control_topology(ev_entry_data)
                    ownership_data.setdefault(
                        _EV_CAPACITY_INPUTS_OWNERSHIP_KEY,
                        self._ev_capacity_inputs(ev_entry_data),
                    )
                    await self.store.async_save_ownership(ownership_data)
            elif ev_provisional_ownership and not self._has_ev_grid_reservation():
                await self._async_clear_provisional_ev_ownership()
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=(
                        OutcomeResult.SKIPPED
                        if no_change
                        else OutcomeResult.APPLIED
                        if action_applied
                        else OutcomeResult.REJECTED
                        if not ev_result.command_sent
                        else OutcomeResult.FAILED
                    ),
                    reason=result_reason,
                    pre_state=ev_result.pre_state,
                    post_state=ev_result.post_state,
                    plan_id=plan.plan_id,
                    ev_entry_data=ev_entry_data,
                    command_sent=ev_result.command_sent,
                    ev_start_dispatched_at=start_dispatched_at,
                )
            )
            return None
        if reason is None and action.asset == ActionAsset.DAIKIN and self.hass is not None:
            if not self.hvac_command_guard():
                await async_discard_unsent_end(self, action, now)
                return None
            hass = self.hass
            existing_ownership = dict(self.store.data.get("ownership", {}))
            existing_hvac_control = dict(existing_ownership.get("hvac_control", {}))
            pending_automation = existing_hvac_control.get(HVAC_PENDING_AUTOMATION_OFF)
            recovery_reason = None
            if existing_hvac_control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY) and not existing_hvac_control.get(
                "main_state_committed"
            ):
                recovery_reason = "hvac_unresolved_main_state_recovery"
            elif (
                isinstance(pending_automation, str)
                and existing_ownership.get("climate_automations", {}).get(pending_automation) == "on"
            ):
                recovery_reason = "hvac_unresolved_automation_recovery"
            if recovery_reason is not None:
                # A new acquisition must not overwrite unresolved command or
                # restoration evidence from the previous attempt.
                await self.async_release_hvac_control(recovery_reason, plan_id=plan.plan_id)
                await async_discard_unsent_end(self, action, now)
                return None
            adapter = DaikinHVACAdapter(hass, self.entry_data)
            zone_context = getattr(adapter, "set_zone_control_context", None)
            if callable(zone_context):
                zone_context(dict(self.options), existing_hvac_control)
            adapter.set_dry_takeover_observation_callback(self.log_dry_takeover_transition)
            # The native read and ownership flush can yield before any device
            # write. User feedback must supersede this preparation as well as
            # the eventual adapter transaction, without a monitoring gap.
            pending_hvac_desired_state: dict[str, Any] = {}
            self.pending_hvac_desired_state = pending_hvac_desired_state
            acquisition_rejection = None

            def pending_supersessions() -> tuple[bool, set[str]]:
                return (
                    pending_hvac_desired_state.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) is True
                    or getattr(adapter, "native_main_override", False),
                    {
                        str(entity_id)
                        for entity_id in pending_hvac_desired_state.get(
                            _PENDING_HVAC_MANUAL_ZONE_IDS_KEY,
                            [],
                        )
                        if str(entity_id)
                    }
                    | getattr(adapter, "native_zone_overrides", set()),
                )

            def window_rejection(current: datetime) -> str | None:
                if not _inside_execution_window(action, current):
                    return "hvac_action_outside_execution_window"
                if AI_END in action.desired_state and (price := self.entry_data.get(CONF_AMBER_IMPORT_PRICE)):
                    state = available_state(hass, price)
                    live = live_import_interval(state.attributes, state.state) if state is not None else {}
                    valid, _ = import_interval_status(live, current, self._dispatch_import_price(context, current))
                    captured = context.climate_inputs.get("import_interval") if context else None
                    if state is None or not valid or (captured is not None and captured != live):
                        return "import_interval_pending"
                if (
                    action.desired_state.get(AI_ESTIMATED_PRECONDITIONING)
                    and not action.desired_state.get("zone_intent")
                    and self.entry_data.get(CONF_HVAC_ZONE_MAPPINGS)
                ):
                    return shared_room_rejection(hass, self.entry_data, self.options, action.desired_state, current)
                return None

            def preparation_rejection() -> str | None:
                if pending_hvac_desired_state.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) or pending_hvac_desired_state.get(
                    _PENDING_HVAC_MANUAL_ZONE_IDS_KEY
                ):
                    return "manual_hvac_override_detected"
                current = dt_util.utcnow()
                if refusal := window_rejection(current):
                    return refusal
                helper_entity = self.entry_data.get(CONF_CLIMATE_MANUAL_OVERRIDE)
                helper = self.hass.states.get(helper_entity) if self.hass and helper_entity else None
                if helper is not None and helper.state == "on":
                    return "manual_hvac_override_active"
                if AI_END in action.desired_state and not self._ai_hvac_grid_available(context, current):
                    return "ai_hvac_grid_projection_stale"
                return (
                    plan_dispatch_rejection()
                    or ai_acquisition_rejection(action, current, self.options)
                    or self._ai_live_safety_rejection(action)
                    or self._control_rejection_reason(action, current)
                )

            first_write = True

            def acquisition_guard() -> str | None:
                nonlocal acquisition_rejection, first_write
                # Our own automation and zone feedback can invalidate the input
                # generation. The phase deadline still bounds every later write.
                if not first_write:
                    return window_rejection(dt_util.utcnow())
                first_write = False
                acquisition_rejection = preparation_rejection()
                return acquisition_rejection

            try:
                prepare_off_start = getattr(adapter, "async_prepare_off_start", None)
                if self.options.get("hvac_safe_off_start") is True and callable(prepare_off_start):
                    await prepare_off_start(action)
                if action.desired_state.get("zone_intent"):
                    acquisition_rejection = await adapter.async_prepare_paired_zones(action.desired_state)
                ownership_before = deepcopy(dict(self.store.data.get("ownership", {})))
                if action.desired_state.get(AI_ESTIMATED_PRECONDITIONING):
                    acquisition_rejection = acquisition_rejection or adapter.prepare_running_zones(action.desired_state)
                automation_snapshot, zone_snapshot = adapter.takeover_snapshot()
                main_snapshot = adapter.main_takeover_snapshot()
                if not action.desired_state.get("enable_zones"):
                    zone_snapshot = {}
                elif action.desired_state.get("configured_zones_only") is not True:
                    zone_snapshot = {
                        entity_id: state
                        for entity_id, state in zone_snapshot.items()
                        if entity_id.split(".", 1)[0] != "climate"
                    }
                ownership_transaction = HVACOwnershipTransaction(ownership_before, now)

                async def persist_with_supersessions(write: Callable[[bool, set[str]], Awaitable[None]]) -> None:
                    # Manual changes can arrive while ownership is being saved.
                    # Reconcile them before releasing the pending markers, even when the save is interrupted.
                    interruption: Exception | asyncio.CancelledError | None = None
                    while True:
                        supersessions = pending_supersessions()
                        try:
                            with preserve_cancellation(interruption):
                                await write(*supersessions)
                        except (Exception, asyncio.CancelledError) as error:
                            if supersessions == pending_supersessions():
                                raise
                            interruption = error if isinstance(error, asyncio.CancelledError) else interruption or error
                            continue
                        if supersessions == pending_supersessions():
                            if interruption is not None:
                                raise interruption
                            return

                async def persist_pre_dispatch_recovery(
                    automations: dict[str, str],
                    unsent: dict[str, Any] | None,
                    prior_confirmation: dict[str, Any] | None = None,
                ) -> None:
                    # The takeover stopped before any head or zone dispatch.
                    # Keep the earlier ownership and only the new automation
                    # work that may need recovery if this task is interrupted.
                    pending_result = HVACCommandResult(
                        False,
                        "hvac_acquisition_rollback_failed",
                        {},
                        {},
                        automations,
                        not automations,
                    )

                    async def write_recovery(main_superseded: bool, zones_superseded: set[str]) -> None:
                        head = self._owned_hvac_entry_data().get(CONF_DAIKIN_CLIMATE)
                        current = deepcopy(self.store.data.get("ownership", {}))
                        control = current.get("hvac_control", {})
                        # Keep prior memory in the ownership transaction. This
                        # attempt's unused memory must not gate automation recovery.
                        for field in (
                            "off_start_control_data",
                            "off_start_identity",
                            "attempt_snapshot",
                            "running_zone_source",
                        ):
                            control.pop(field, None)
                        cycle = self.store.data.get("hvac_cycle", {})
                        updated_cycle = cycle
                        if unsent is not None:
                            updated_cycle = retire_cycle_intent(cycle, unsent)
                            current_confirmation = control.get("command_confirmation", {})
                            if (
                                not current_confirmation
                                or current_confirmation.get("context_id") == unsent["context_id"]
                            ):
                                control.pop("command_confirmation", None)
                                # Use the pending record at replacement time. The acquisition
                                # snapshot may still contain an already-confirmed write.
                                if previous := pending_hvac_confirmation(prior_confirmation, updated_cycle, head):
                                    control["command_confirmation"] = previous
                        discard_superseded_confirmation(control, head if main_superseded else None, zones_superseded)
                        recovery = ownership_transaction.complete(
                            pending_result,
                            current,
                            action.desired_state,
                            main_state_superseded=main_superseded,
                            superseded_zone_entity_ids=zones_superseded,
                        )
                        assert recovery is not None
                        pending_off = getattr(adapter, "pending_automation_off", None)
                        if isinstance(pending_off, str) and automations.get(pending_off) == "on":
                            recovery["hvac_control"][HVAC_PENDING_AUTOMATION_OFF] = pending_off
                        async with self.store.async_delay_save():
                            if updated_cycle != cycle:
                                await self.store.async_save_hvac_cycle(updated_cycle)
                            await self.store.async_save_ownership(recovery)
                            await self._async_flush_provisional_state()

                    await persist_with_supersessions(write_recovery)

                adapter.set_pre_dispatch_recovery_callback(persist_pre_dispatch_recovery)
                provisional_ownership_data = ownership_transaction.prepare(
                    action.desired_state, automation_snapshot, zone_snapshot, main_snapshot
                )
                acquisition_rejection = acquisition_rejection or preparation_rejection()
                if acquisition_rejection is None:
                    try:
                        await self.store.async_save_ownership(provisional_ownership_data)
                        await self._async_flush_provisional_state()
                    except BaseException as interruption:
                        if adapter.observe_takeover_capability(action.desired_state) or any(pending_supersessions()):
                            with preserve_cancellation(interruption):
                                await persist_pre_dispatch_recovery({}, None)
                        raise
                acquisition_rejection = acquisition_rejection or preparation_rejection()
                preparation_issues = tuple(adapter.observe_takeover_capability(action.desired_state))
                preparation_reason = acquisition_rejection or (
                    ",".join(preparation_issues) if preparation_issues else None
                )
                preparation_capability_refused = HVAC_DRY_ZONE_TARGETS_ABSENT in preparation_issues or (
                    acquisition_rejection is None and bool(preparation_issues)
                )
                adapter.set_main_state_persistence_callback(self._async_persist_provisional_hvac_main_state)
                # Preparation has issued no commands. Only now may requested
                # controls explain feedback; retain earlier manual markers.
                pending_hvac_desired_state.update(action.desired_state)
                retire_cycle_intent = self._configure_pending_hvac_adapter(
                    adapter,
                    pending_hvac_desired_state,
                )
                adapter.set_acquisition_guard(acquisition_guard)
                try:
                    if preparation_reason is not None:
                        # A rejected preparation has no actuator work to undo.
                        hvac_result = HVACCommandResult(
                            False,
                            preparation_reason,
                            {},
                            {},
                            {},
                            True,
                            command_sent=False,
                            capability_issues=preparation_issues,
                            capability_refused=preparation_capability_refused,
                        )
                    else:
                        hvac_result = await adapter.async_execute(action)
                except Exception:  # noqa: BLE001 - preserve manual evidence before the executor boundary re-raises.
                    main_state_superseded, superseded_zone_entity_ids = pending_supersessions()
                    if main_state_superseded or superseded_zone_entity_ids:
                        # An adapter bug must not discard the synchronous user
                        # marker before it has removed stale recovery snapshots.
                        await self.async_persist_hvac_manual_supersessions(
                            main_state_superseded,
                            superseded_zone_entity_ids,
                        )
                    raise
                no_change = hvac_result.reason == "already_in_desired_hvac_state" and not bool(hvac_result.command_sent)
                live_capability_issues = getattr(hvac_result, "capability_issues", ())
                capability_refused = hvac_result.rollback_succeeded is True and getattr(
                    hvac_result,
                    "capability_refused",
                    False,
                )
                rejected_before_dispatch = acquisition_rejection is not None and not hvac_result.command_sent
                admission_refused = capability_refused or rejected_before_dispatch
                confirmed_at = dt_util.utcnow()

                async def write_completion(main_superseded: bool, zones_superseded: set[str]) -> None:
                    owned_head = self._owned_hvac_entry_data().get(CONF_DAIKIN_CLIMATE) if main_superseded else None
                    completed_ownership = ownership_transaction.complete(
                        hvac_result,
                        dict(self.store.data.get("ownership", {})),
                        action.desired_state,
                        main_state_superseded=main_superseded,
                        superseded_zone_entity_ids=zones_superseded,
                        confirmed_at=confirmed_at,
                    )
                    if completed_ownership is None:
                        return
                    control = completed_ownership.get("hvac_control", {})
                    discard_superseded_confirmation(control, owned_head, zones_superseded)
                    await self.store.async_save_ownership(completed_ownership)
                    if admission_refused:
                        await self._async_flush_provisional_state()

                try:
                    if not (no_change or admission_refused):
                        await self._async_record_command_attempt(action, now)
                    if (
                        not hvac_result.applied
                        and not admission_refused
                        and hvac_result.reason
                        not in {
                            "hvac_action_outside_execution_window",
                            "import_interval_pending",
                        }
                    ):
                        await self._async_pause_asset_control(
                            action.asset,
                            now,
                            hvac_result.reason,
                            ACTION_BACKOFF_DURATION,
                        )
                finally:
                    # Bookkeeping can be interrupted after the adapter has returned a definite result.
                    with preserve_cancellation(sys.exception()):
                        await persist_with_supersessions(write_completion)
            finally:
                self.pending_hvac_desired_state = None
            if (
                not hvac_result.applied
                and not admission_refused
                and (action.desired_state.get("zone_intent") or action.desired_state.get("zone_control_blocked"))
                and self.hvac_command_guard()
            ):
                await self.async_release_hvac_control("zone_subset_failed", plan_id=plan.plan_id)
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=(
                        OutcomeResult.REJECTED
                        if admission_refused
                        else OutcomeResult.SKIPPED
                        if no_change
                        else OutcomeResult.APPLIED
                        if hvac_result.applied
                        else OutcomeResult.FAILED
                    ),
                    reason=hvac_result.reason,
                    pre_state=hvac_result.pre_state,
                    post_state=hvac_result.post_state,
                    plan_id=plan.plan_id,
                    command_sent=(
                        hvac_result.command_sent
                        if AI_END in action.desired_state or admission_refused or live_capability_issues
                        else None
                    ),
                    capability_issues=live_capability_issues,
                )
            )
            if rejected_before_dispatch:
                await async_discard_unsent_end(self, action, now)
                await self._async_flush_provisional_state()
            return None
        if reason is None and action.asset == ActionAsset.ENPHASE and self.hass is not None:
            enphase_dispatch_rejected = False

            def recheck_enphase_dispatch() -> str | None:
                nonlocal enphase_dispatch_rejected
                rejection = action_dispatch_rejection(action)
                enphase_dispatch_rejected = rejection is not None
                return rejection

            async def record_profile_outcome(outcome: ActionOutcome) -> None:
                # Stage the attempt ledger first. A failure in either save
                # must not prevent the other accounting path from running.
                try:
                    await self.store.async_add_outcome(outcome)
                finally:
                    if outcome.command_sent:
                        with preserve_cancellation(sys.exception()):
                            await self._async_record_command_attempt(action, now)

            transaction = EnphaseControlTransaction(self.store, EnphaseProfileAdapter(self.hass, self.entry_data), now)
            try:
                enphase_result = await transaction.async_execute(action, dispatch_guard=recheck_enphase_dispatch)
                if (
                    not enphase_result.command_sent
                    or enphase_result.rollback_succeeded is True
                    or enphase_result.reason == PROFILE_SUPERSEDED
                ):
                    await async_discard_unsent_end(self, action, now)
                elif enphase_result.applied:
                    await async_confirm_enphase_end(self, action, now)
            except BaseException as error:
                # Interrupted service and post-dispatch persistence failures
                # are uncertain attempts. Local admission failures are free.
                if transaction.dispatched:
                    with preserve_cancellation(error):
                        await record_profile_outcome(
                            self._action_outcome(
                                action,
                                now,
                                result=OutcomeResult.FAILED,
                                reason="enphase_profile_dispatch_interrupted",
                                pre_state={},
                                post_state={},
                                plan_id=plan.plan_id,
                                command_sent=True,
                            )
                        )
                raise
            if enphase_dispatch_rejected or (not enphase_result.applied and not enphase_result.command_sent):
                result = OutcomeResult.REJECTED
            elif not enphase_result.applied:
                result = OutcomeResult.FAILED
            else:
                result = OutcomeResult.APPLIED if enphase_result.command_sent else OutcomeResult.SKIPPED
            await record_profile_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=result,
                    reason=enphase_result.reason,
                    pre_state=enphase_result.pre_state,
                    post_state=enphase_result.post_state,
                    plan_id=plan.plan_id,
                    command_sent=enphase_result.command_sent,
                )
            )
            if result == OutcomeResult.FAILED:
                await self._async_pause_asset_control(action.asset, now, enphase_result.reason, ACTION_BACKOFF_DURATION)
            return None
        reason = reason or "unsupported_asset_execution"
        await self.store.async_add_outcome(
            self._action_outcome(
                action,
                now,
                result=OutcomeResult.SKIPPED if reason == "dry_run" else OutcomeResult.REJECTED,
                reason=reason,
                pre_state={},
                post_state={},
                plan_id=plan.plan_id,
            )
        )
        return None

    def _record_meter_start(
        self,
        adapter: EVChargerAdapter,
        context: DecisionContext | None,
        previous: dict[str, Any],
        action: ControlAction,
    ) -> None:
        """Only a confirmed start from idle with valid metering can open a window."""
        if getattr(adapter, "session", None):
            limit = action.desired_state["power_limit"]
            self._session_limit = (adapter.session, limit["value"], limit["physical_power_kw"])
        if (
            context is not None
            and context.ev_charging is False
            and not previous.get("ev_smart_charging_state")
            and context.ev_evidence.get("power_capability") is not None
        ):
            self._ev_meter_start = adapter.first_start_dispatch

    def _confirmed_running_kw(self, entities: dict[str, str], amps: float, now: datetime) -> float:
        """Require independent live evidence before relying on a running session's cap."""
        hass = self.hass
        if hass is None:
            return 0.0
        cap = power_capability(available_state(hass, entities.get("ev_power_limit_entity")), self.options)
        if (
            cap is None
            or cap.unit != "A"
            or cap.current != amps
            or not entities.get("update_status")
            or not entities.get("mode_sensor")
            or not entities.get("ev_power_entity")
            or session_amps(hass, entities) != amps
            or manual_handover_required(hass, self.entry_data)
            or any(
                entities.get(key) != self.entry_data.get(key)
                for key in (
                    "ev_charger_entity",
                    "ev_connected_entity",
                    "ev_charging_entity",
                    "ev_power_entity",
                    "ev_power_limit_entity",
                )
            )
            or any(
                getattr(available_state(hass, entities.get(key)), "state", None) != "on"
                for key in ("ev_charger_entity", "ev_connected_entity", "ev_charging_entity")
            )
        ):
            return 0.0
        kw = amps * cap.kw_per_unit
        power = measured(hass.states.get(entities["ev_power_entity"]), now, "power")
        if (
            cap.setpoint(kw) != amps
            or kw > self.options[CONF_EV_CHARGE_RATE_KW] + 1e-6
            or not 0 < (power or 0) <= kw + 0.01
        ):
            return 0.0
        return kw

    def _reconcile_manual_session(self, context: DecisionContext, now: datetime) -> None:
        """Adopt only an independently verified manual Green limit with shared capacity."""
        evidence = context.ev_evidence
        cap = evidence.get("power_capability")
        if (
            not self._session_limit
            or not evidence.get("external_hold")
            or not cap
            or (timestamp(evidence.get("green_hold_until")) or now) <= now
            or not context.slots
            or not self.entry_id
            or self.ev_start_limit_feedback
        ):
            return
        entities, amps, _ = self._session_limit
        reservations = self._ev_grid_reservations()
        if (
            cap.current == amps
            or cap.entity_id != entities.get("ev_power_limit_entity")
            or not reservations
            or not _planner_controlled_ev_reservation(reservations.get(self.entry_id))
            or (slot := self.live_load_slot(context)) is None
            or entities != metered_entities(self.hass, self.entry_data)
        ):
            return
        kw = self._confirmed_running_kw(entities, cap.current, now)
        if not kw or ev_grid_headroom_reason(
            reservations, self.entry_id, replace(context, slots=[slot]), kw, self.options[CONF_GRID_IMPORT_LIMIT_KW]
        ):
            return
        self.sync_ev_grid_reservation()
        if _positive_float(reservations[self.entry_id].get("load_kw")) >= kw:
            self._session_limit = (entities, cap.current, kw)

    def _session_limit_failed(self, now: datetime) -> bool:
        """An observed excess is never covered by the missing-meter grace."""
        if self._session_limit is None or self.hass is None:
            return False
        entities, amps, kw = self._session_limit
        actual = session_amps(self.hass, entities)
        power = measured(self.hass.states.get(entities["ev_power_entity"]), now, "power")
        return actual is None or actual > amps or (power is not None and power > kw + 0.01)

    def _clear_meter_start(self) -> None:
        self._ev_meter_start = None
        if self._ev_meter_waiting and self.ev_meter_deadline_callback is not None:
            self._ev_meter_waiting = False
            self.ev_meter_deadline_callback(None)

    def _awaiting_startup_meter(self, context: DecisionContext, now: datetime) -> bool:
        """Defer only missing power feedback for a confirmed, newly dispatched start."""
        start = self._ev_meter_start
        if start is None or self.ev_meter_deadline_callback is None:
            return False
        deadline = start + EV_METER_GRACE
        if not start <= now < deadline or context.ev_connected is not True:
            self._clear_meter_start()
            return False
        if "ev_power_feedback_unavailable" not in context.input_issues:
            # The executor may evaluate other actions from the pre-start snapshot.
            if context.ev_charging is True or self._ev_meter_waiting:
                self._clear_meter_start()
            return False
        if context.ev_charging is not True:
            self._clear_meter_start()
            return False
        if not self._ev_meter_waiting:
            self.ev_meter_deadline_callback(deadline)
            self._ev_meter_waiting = True
        return True

    def _owned_ev_safety_stop(
        self,
        plan: EnergyPlan,
        context: DecisionContext | None,
    ) -> PlanAction | None:
        """Return a stop when planner-owned EV power must be made safe."""
        if not self.ev_command_guard()():
            return None
        now = dt_util.utcnow()
        pause = self.store.data.get("control_pause")
        if ev_stop_failure_paused(pause, now):
            return None
        if _ev_safety_stop_attempt_limit_reached(
            self.store.data.get("execution_audit"),
            now,
        ) or _ev_safety_stop_block_active(
            self.store.data.get("command_rate_limits"),
            now,
        ):
            return None
        if _ev_safety_stop_backoff_active(
            self.store.data.get("execution_audit"),
            now,
            limits=self.store.data.get("command_rate_limits"),
        ):
            return None
        ownership = self.store.data.get("ownership")
        has_owned_ev_state = isinstance(ownership, dict) and bool(ownership.get("ev_smart_charging_state"))
        reservations = self._ev_grid_reservations()
        current_reservation = (
            reservations.get(self.entry_id) if self.entry_id and isinstance(reservations, dict) else None
        )
        has_ev_reservation = _planner_controlled_ev_reservation(current_reservation)
        if not has_owned_ev_state and not has_ev_reservation:
            return None
        disconnected = context is not None and context.ev_connected is False
        if has_owned_ev_state and context is not None and self._awaiting_startup_meter(context, now):
            # The same issue also caps EV confidence. Scope the exception to this
            # stop decision, leaving the plan, diagnostics and acquisition gates intact.
            context = replace(
                context,
                input_issues=[issue for issue in context.input_issues if issue != "ev_power_feedback_unavailable"],
            )
        if has_owned_ev_state and context is not None and context.ev_charging:
            self._reconcile_manual_session(context, now)
        if has_owned_ev_state and context is not None and context.ev_charging and self._session_limit_failed(now):
            context = replace(context, input_issues=[*context.input_issues, "ev_session_limit_unconfirmed"])
        ev_input_issue = bool(
            context is not None and any(str(issue).startswith("ev_") for issue in context.input_issues)
        )
        manual_starts = {
            override.reason
            for override in (context.active_overrides if context else ())
            if override.kind == "manual_ev_charging"
            and override.reason in {"manual_start", "charge_now"}
            and (now < override.expires_at if override.expires_at is not None else override.reason == "manual_start")
        }
        charge_now = "charge_now" in manual_starts or bool(context and context.ev_evidence.get("vehicle_mode") == NOW)
        green_owned = bool(self.store.data.get("ev_green_runtime", {}).get("key"))
        target_reached = bool(
            (charge_now or green_owned and not self.options.get("ev_keep_charger_on"))
            and context is not None
            and context.current_ev_soc_percent is not None
            and context.ev_target_soc_percent is not None
            and context.current_ev_soc_percent >= context.ev_target_soc_percent
        )
        renewal_required = False
        if context is not None and not charge_now and self.options.get("ev_price_limit_enabled"):
            ai_owned = has_ai_end(ownership, ActionAsset.EV) if isinstance(ownership, dict) else False
            price = self._dispatch_import_price(context, now)
            telemetry = settle_spending(self.store.data.get("ev_telemetry", {}), now)
            ev_input_issue = ev_input_issue or price_stop_required(
                self.options,
                telemetry,
                price,
                lease_at=now if ai_owned else None,
            )
            if not ev_input_issue and price is not None and premium_price(self.options, price):
                prior = self.current_ev_allocation_deadline()
                renewal_required = prior is None or prior <= now or not premium_lease_active(telemetry, now)
        ev_confidence_ineligible = bool(
            context is not None
            and not asset_meets_confidence_threshold(
                ActionAsset.EV,
                context,
                self.options,
            )
        )
        unhealthy_inputs = bool(
            context is not None
            and (
                context.input_health not in {InputHealth.HEALTHY, InputHealth.DEGRADED}
                or ev_input_issue
                or ev_confidence_ineligible
            )
        )
        recovered_reservation = has_ev_reservation and not has_owned_ev_state
        ev_control_disabled = (
            has_ev_reservation
            and not manual_starts
            and not strict_bool(self.options.get(CONF_EV_CONTROL_ENABLED), default=False)
        )
        reservation_safety_issue = self._ev_reservation_safety_issue(context) if has_ev_reservation else None
        plan_safety_issue = next(
            (issue for issue in plan.input_issues if issue in _EV_SAFETY_PLAN_ISSUES),
            None,
        )
        if not (
            disconnected
            or target_reached
            or unhealthy_inputs
            or recovered_reservation
            or ev_control_disabled
            or reservation_safety_issue is not None
            or plan_safety_issue is not None
            or renewal_required
        ):
            return None
        if disconnected:
            charging_reason = "ev_disconnected_safety_stop"
        elif target_reached:
            charging_reason = "ev_charge_now_target_reached" if charge_now else "ev_target_reached"
        elif unhealthy_inputs:
            charging_reason = "ev_input_health_safety_stop"
        elif recovered_reservation:
            charging_reason = "ev_recovered_reservation_safety_stop"
        elif ev_control_disabled:
            charging_reason = "ev_control_disabled_safety_stop"
        elif reservation_safety_issue is not None:
            charging_reason = f"ev_{reservation_safety_issue}_safety_stop"
        elif plan_safety_issue is not None:
            charging_reason = f"ev_{plan_safety_issue}_safety_stop"
        else:
            charging_reason = _EV_PREMIUM_LEASE_MISSING
        return PlanAction(
            action_id=f"{plan.plan_id}-ev-owned-safety-stop",
            plan_id=plan.plan_id,
            asset=ActionAsset.EV,
            kind=ActionKind.EV_STOP,
            desired_state={
                "charging_required_now": False,
                "charging_reason": charging_reason,
                "ev_safety_stop": True,
                "input_health_safety_stop": unhealthy_inputs,
            },
            execute_not_before=plan.created_at,
            execute_not_after=plan.created_at + timedelta(minutes=max(int(plan.interval_minutes), 1)),
            hard_constraints=[],
            reason_codes=[charging_reason],
            expected_cost_delta=None,
            confidence=1.0,
        )

    def _ev_reservation_safety_issue(
        self,
        context: DecisionContext | None,
    ) -> str | None:
        """Return a hard shared-limit issue for an existing EV reservation."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id or context is None or not context.slots:
            return None
        self._discard_stale_ev_grid_reservations(reservations)
        current = reservations.get(self.entry_id)
        if not isinstance(current, dict):
            return None
        other_reservations = [
            item for entry_id, item in reservations.items() if entry_id != self.entry_id and isinstance(item, dict)
        ]
        projected_import_kw, _projected_export_kw = _projected_grid_flows_kw(context.slots[0])
        if projected_import_kw is None:
            return None
        own_load_kw = _positive_float(current.get("load_kw"))
        represented_ev_load_kw = _positive_float(context.slots[0].projected_ev_load_kw)
        additional_own_load_kw = max(
            own_load_kw - represented_ev_load_kw,
            0.0,
        )
        other_load_kw = sum(_positive_float(item.get("load_kw")) for item in other_reservations)
        household_limit_kw = min(
            _positive_float(item.get("limit_kw")) for item in reservations.values() if isinstance(item, dict)
        )
        if projected_import_kw + additional_own_load_kw + other_load_kw > household_limit_kw + 1e-6:
            claim = self._ev_grid_shedding_claim()
            if claim is None:
                self._set_ev_grid_shedding_claim(self.entry_id)
                claim = self.entry_id
            if claim == self.entry_id:
                return "multi_ev_grid_import_limit_exceeded" if other_reservations else "grid_import_limit_exceeded"
            return None
        self._clear_ev_grid_shedding_claim(self.entry_id)
        return None

    async def async_release_hvac_control(
        self,
        reason: str,
        *,
        plan_id: str = "manual_hvac_release",
        action: ControlAction | None = None,
        preserve_zone_entity_id: str | None = None,
        preserve_main_state: bool = False,
    ) -> ActionOutcome:
        """Release only planner-owned HVAC automation and zone state."""
        now = dt_util.utcnow()
        ownership = dict(self.store.data.get("ownership", {}))
        hvac_control = dict(ownership.get("hvac_control", {}))
        automation_states = dict(ownership.get("climate_automations", {}))
        zone_states = dict(hvac_control.get("zone_states", {}))
        main_state = dict(hvac_control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY, {}))
        main_state_superseded = preserve_main_state and _HVAC_MAIN_STATE_OWNERSHIP_KEY in hvac_control
        if preserve_main_state:
            main_state = {}
            # A main-entity manual change supersedes any failed acquisition
            # snapshot; a release must not overwrite the user's new state.
            hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
        owned_data = self._owned_hvac_entry_data()
        preserved_zone_ids = (
            superseded_entities(owned_data, {preserve_zone_entity_id}) if (preserve_zone_entity_id) else set()
        )
        superseded_confirmation = discard_superseded_confirmation(
            hvac_control,
            owned_data.get(CONF_DAIKIN_CLIMATE) if preserve_main_state else None,
            preserved_zone_ids,
        )
        zone_state_superseded = bool(preserved_zone_ids & zone_states.keys())
        if preserve_zone_entity_id:
            for entity_id in preserved_zone_ids:
                zone_states.pop(entity_id, None)
            # A failed release may retain unresolved ownership for a later retry.
            # Do not retain the user-controlled zone or that retry would overwrite
            # the manual target that caused this release.
            hvac_control["zone_states"] = zone_states
        if main_state_superseded or zone_state_superseded or superseded_confirmation:
            # Make user supersession crash-safe before any release call can
            # mutate another actuator. Startup recovery must never see and
            # replay either stale main or zone snapshots.
            ownership["hvac_control"] = hvac_control
            await self.store.async_save_ownership(ownership)
            await self._async_flush_provisional_state()
        if not self.hvac_restore_guard():
            outcome = ActionOutcome(
                action_id=getattr(action, "action_id", None) or "release_hvac_control",
                attempted_at=now,
                result=OutcomeResult.FAILED,
                reason="manual_hvac_handoff_pending",
                pre_state={},
                post_state={},
                plan_id=plan_id,
                asset=str(ActionAsset.DAIKIN),
                kind=str(ActionKind.RELEASE_HVAC),
                service_target="hvac_release",
            )
            await self.store.async_add_outcome(outcome)
            return outcome
        had_hvac_ownership = bool(
            automation_states
            or zone_states
            or hvac_control
            or ownership.get("planner_takeover_started_at")
            or ownership.get("planner_hvac_action_expires_at")
        )
        if not had_hvac_ownership:
            result = None
            failed = False
        elif self.hass is None:
            result = None
            failed = bool(automation_states or zone_states or hvac_control)
        else:
            try:
                from .daikin_memory import owned_control_data

                restore_data = owned_control_data(self.entry_data, hvac_control)
                adapter = DaikinHVACAdapter(self.hass, restore_data)
                adapter.set_zone_control_context(dict(self.options), hvac_control)
                adapter.set_main_state_persistence_callback(self._async_persist_provisional_hvac_main_state)
                pending_hvac_desired_state: dict[str, Any] = {
                    "restore_zones": zone_states,
                    "restore_main": main_state,
                }
                self.pending_hvac_desired_state = pending_hvac_desired_state
                self._configure_pending_hvac_adapter(
                    adapter,
                    pending_hvac_desired_state,
                )
                try:
                    result = (
                        await adapter.async_restore(automation_states, zone_states, main_state)
                        if main_state
                        else await adapter.async_restore(automation_states, zone_states)
                        if zone_states
                        else await adapter.async_restore(automation_states)
                    )
                finally:
                    self.pending_hvac_desired_state = None
            except Exception:  # noqa: BLE001 - release must fail closed and retain ownership.
                result = None
                failed = True
            else:
                failed = not bool(getattr(result, "rollback_succeeded", result.applied))
            main_state_superseded = pending_hvac_desired_state.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) is True
            superseded_zone_entity_ids = {
                str(entity_id)
                for entity_id in pending_hvac_desired_state.get(
                    _PENDING_HVAC_MANUAL_ZONE_IDS_KEY,
                    [],
                )
                if str(entity_id)
            }
            if main_state_superseded or superseded_zone_entity_ids:
                # An unexpected adapter exception can bypass its normal result
                # filtering. Preserve the listener's synchronous supersession
                # markers before rebuilding retry ownership from local copies.
                await self.async_persist_hvac_manual_supersessions(
                    main_state_superseded,
                    superseded_zone_entity_ids,
                )
                if main_state_superseded:
                    main_state = {}
                    hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
                for entity_id in superseded_zone_entity_ids:
                    zone_states.pop(entity_id, None)
                hvac_control["zone_states"] = zone_states
        released_until = None if action is None else action.desired_state.get("released_until")
        if released_until is not None:
            # The comfort hold is independent of whether every actuator can be
            # restored on this attempt. Keep it through retries so a later
            # successful release cannot forget the no-reacquisition boundary.
            ownership["hvac_release_hold_until"] = released_until
        if not failed:
            for key in (
                "climate_automations",
                "hvac_control",
                "planner_takeover_started_at",
                "planner_hvac_action_expires_at",
            ):
                ownership.pop(key, None)
        else:
            if result is not None:
                ownership["climate_automations"] = dict(result.saved_automation_states)
                hvac_control["zone_states"] = {
                    entity_id: state
                    for entity_id, state in dict(getattr(result, "saved_zone_states", {})).items()
                    if entity_id not in superseded_zone_entity_ids
                }
                saved_main_result = getattr(result, "saved_main_state", None)
                unresolved_main_state = dict(
                    {} if main_state_superseded else main_state if saved_main_result is None else saved_main_result
                )
                if unresolved_main_state:
                    hvac_control[_HVAC_MAIN_STATE_OWNERSHIP_KEY] = unresolved_main_state
                else:
                    hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
            hvac_control.pop("main_state_committed", None)
            hvac_control["required_evidence_lost"] = "hvac_release_failed"
            ownership["hvac_control"] = hvac_control
        if failed:
            copy_off_start_recovery(hvac_control, self.store.data.get("ownership", {}).get("hvac_control"))
            copy_pending_confirmation(hvac_control, self.store.data.get("ownership", {}).get("hvac_control"))
        await self.store.async_save_ownership(ownership)
        no_change = bool(
            not failed and not had_hvac_ownership and (result is None or result.pre_state == result.post_state)
        )
        outcome = ActionOutcome(
            action_id=(getattr(action, "action_id", None) or "release_hvac_control"),
            attempted_at=now,
            result=(OutcomeResult.FAILED if failed else OutcomeResult.SKIPPED if no_change else OutcomeResult.RESTORED),
            reason=(
                "hvac_release_exception"
                if result is None and failed
                else "already_released_hvac_control"
                if no_change
                else result.reason
                if result is not None
                else reason
            ),
            pre_state={} if result is None else result.pre_state,
            post_state={} if result is None else result.post_state,
            plan_id=plan_id,
            asset=str(ActionAsset.DAIKIN),
            kind=str(ActionKind.RELEASE_HVAC),
            service_target="hvac_release",
            desired_state={"release_reason": reason},
        )
        await self.store.async_add_outcome(outcome)
        if not failed:
            await self.async_resolve_restore_notifications("daikin")
        return outcome

    async def async_restore_safe_state(self, reason: str, *, preserve_export_retry: bool = False) -> ActionOutcome:
        """Restore planner ownership state and notify the user."""
        return await self._async_restore_safe_state(reason, assets=None, preserve_export_retry=preserve_export_retry)

    def ev_restore_feedback(self) -> EVRestoreFeedback:
        """Describe the saved feedback used to restore owned or reserved charging."""
        ownership = self.store.data.get("ownership", {})
        command_entity = ownership.get(_EV_COMMAND_ENTITY_OWNERSHIP_KEY)
        saved_state = ownership.get("ev_smart_charging_state")
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "")
        if not saved_state and not _planner_controlled_ev_reservation(reservation):
            return EVRestoreFeedback()
        entry_data = self._ev_restore_entry_data(ownership)
        controls = (command_entity, entry_data.get(CONF_EV_CHARGER), entry_data.get(CONF_EV_SMART_CHARGING))
        saved_limit = saved_state.get("ev_power_limit_entity") if isinstance(saved_state, dict) else None
        saved_unit = saved_state.get("ev_power_limit_unit") if isinstance(saved_state, dict) else None
        return EVRestoreFeedback(
            control_entity_ids=tuple(target for target in controls if isinstance(target, str) and target),
            charging_entity_id=entry_data.get(CONF_EV_CHARGING),
            connection_entity_id=entry_data.get(CONF_EV_CONNECTED),
            power_entity_id=entry_data.get("ev_power_entity") if saved_limit is not None else None,
            native_limit_entity_id=entry_data.get("ev_power_limit_entity"),
            native_limit_value=finite(saved_limit),
            native_limit_unit=saved_unit,
        )

    def _ev_restore_entry_data(self, ownership: dict[str, Any]) -> dict[str, Any]:
        topology = ownership.get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
        if not isinstance(topology, dict):
            return self.entry_data
        capacity_inputs = ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, {})
        connected = capacity_inputs.get(CONF_EV_CONNECTED) if isinstance(capacity_inputs, dict) else None
        return {**topology, CONF_EV_CONNECTED: connected} if isinstance(connected, str) else dict(topology)

    def managed_ev_feedback(self, entry_data: dict[str, Any]) -> tuple[str | None, str | None]:
        """Use the original EV meter and limiter until control is released."""
        topology = self.store.data.get("ownership", {}).get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
        data = topology if isinstance(topology, dict) else entry_data
        return data.get("ev_power_entity"), data.get("ev_power_limit_entity")

    def remapped_owned_ev_feedback(self, entry_data: dict[str, Any]) -> tuple[str | None, str | None]:
        """Return original power and native-cap sources missing from the current watch."""
        power_id, limit_id = self.managed_ev_feedback(entry_data)
        current_power = entry_data.get("ev_power_entity")
        current_limit = entry_data.get("ev_power_limit_entity")
        return (
            power_id if power_id != current_power or (limit_id and not current_limit) else None,
            limit_id if limit_id != current_limit else None,
        )

    def hvac_restore_entity_ids(self) -> tuple[str, ...]:
        """Return saved actuator and guard inputs needed by HVAC restoration."""
        from .daikin_memory import owned_control_data

        ownership = self.store.data.get("ownership", {})
        automations = ownership.get("climate_automations", {})
        control = ownership.get("hvac_control", {})
        if not automations and not control:
            return ()
        data = owned_control_data(self.entry_data, control)
        targets = [*automations, *control.get("zone_states", {})]
        for key in (CONF_DAIKIN_CLIMATE, CONF_CLIMATE_CHANGE_FROM_SCHEDULER, CONF_CLIMATE_SCHEDULER_GUARD_TIMER):
            if isinstance(entity := data.get(key), str) and entity:
                targets.append(entity)
        return tuple(dict.fromkeys(targets))

    async def async_restore_device_control(self, asset: str, reason: str) -> ActionOutcome:
        """Restore planner ownership for exactly one device control area."""
        if asset not in {"ev", "daikin", "enphase", EXPORT_ASSET}:
            raise ValueError(f"Unsupported device control asset: {asset}")
        return await self._async_restore_safe_state(reason, assets={asset})

    async def _async_restore_safe_state(
        self,
        reason: str,
        *,
        assets: set[str] | None,
        preserve_export_retry: bool = False,
    ) -> ActionOutcome:
        """Restore all planner ownership or the selected device control areas."""
        profile_attempt = ProfileRestoreAttempt()
        with ExitStack() as observations:
            try:
                return await self._async_restore_devices(
                    reason,
                    assets=assets,
                    preserve_export_retry=preserve_export_retry,
                    observations=observations,
                    profile_attempt=profile_attempt,
                )
            finally:
                with preserve_cancellation(sys.exception()):
                    await profile_attempt.async_record(self.store)

    async def _async_restore_devices(
        self,
        reason: str,
        *,
        assets: set[str] | None,
        preserve_export_retry: bool,
        observations: ExitStack,
        profile_attempt: ProfileRestoreAttempt,
    ) -> ActionOutcome:
        command_guard = self.ev_command_guard()
        now = dt_util.utcnow()
        ownership = dict(self.store.data.get("ownership", {}))
        remaining_ownership = dict(ownership)
        results: list[EVCommandResult | HVACCommandResult | EnphaseCommandResult] = []
        reasons = [reason]
        restore_failed = False
        ev_save_error: Exception | None = None
        native_release: _NativeEVRelease | None = None

        ev_state = dict(ownership.get("ev_smart_charging_state", {}))
        ev_command_entity_id = ownership.get(_EV_COMMAND_ENTITY_OWNERSHIP_KEY)
        reservations = self._ev_grid_reservations()
        current_reservation = (
            reservations.get(self.entry_id) if self.entry_id and isinstance(reservations, dict) else None
        )
        has_ev_reservation = _planner_controlled_ev_reservation(current_reservation)
        hvac_control = dict(ownership.get("hvac_control", {}))
        hvac_state = dict(ownership.get("climate_automations", {}))
        hvac_zone_state = dict(hvac_control.get("zone_states", {}))
        hvac_main_state = dict(hvac_control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY, {}))
        from .battery_discharge import unresolved

        enphase_owned = bool(ownership.get("enphase_profile") or ownership.get("enphase_profile_changed_at"))
        restore_ev = (assets is None or "ev" in assets) and command_guard() and self.ev_restore_guard()
        hvac_in_scope = assets is None or "daikin" in assets
        restore_hvac = hvac_in_scope and self.hvac_restore_guard()
        restore_enphase = (assets is None or "enphase" in assets) and (
            enphase_owned or (reason != "startup_recovery_save_failed" and not unresolved(self))
        )
        if assets is None and self.options.get(CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED) is True:
            preserve_export = (
                preserve_export_retry
                or reason
                in {
                    "startup_grace_unsafe",
                    "startup_auto_recovery",
                    "startup_control_paused",
                }
                or (
                    self.hass is not None
                    and reason
                    in {
                        "startup_auto_recovery_replan_failed",
                        "startup_auto_recovery_replan_unsafe",
                        "production_evidence_contract_changed",
                    }
                    and preserve_retry_on_reload(
                        ownership.get(EXPORT_ASSET, {}),
                        export_target_identity(
                            self.hass,
                            self.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY, ""),
                        ),
                    )
                )
            )
        else:
            preserve_export = False
        restore_export = (assets is None or EXPORT_ASSET in assets) and not preserve_export
        attempted_assets = {
            asset
            for asset, enabled in (
                ("ev", restore_ev),
                ("daikin", restore_hvac),
                ("enphase", restore_enphase),
                (EXPORT_ASSET, restore_export),
            )
            if enabled
        }
        failed_assets: set[str] = set()
        pending_assets: set[str] = set()
        restore_requested = bool(
            (restore_export and ownership.get(EXPORT_ASSET, {}).get("baseline"))
            or (restore_ev and (ev_state or has_ev_reservation))
            or (restore_hvac and (hvac_state or hvac_zone_state or hvac_control))
            or (restore_enphase and enphase_owned)
        )

        if restore_requested and self.hass is None:
            restore_failed = True
            reasons.append("home_assistant_unavailable")
            failed_assets.update(attempted_assets)
        elif self.hass is not None:
            if restore_ev and (ev_state or has_ev_reservation):
                try:
                    ev_entry_data = self._ev_restore_entry_data(ownership)
                    ev_adapter = EVChargerAdapter(
                        self.hass,
                        ev_entry_data,
                        command_guard=command_guard,
                        confirmation_timeout_seconds=float(self.options.get(CONF_EV_CONFIRMATION_TIMEOUT_SECONDS, 30)),
                        confirmation_retries=int(self.options.get(CONF_EV_CONFIRMATION_RETRIES, 1)),
                    )
                    if "ev_power_limit_entity" in ev_state:
                        self._observe_native_ev_adapter(observations, ev_adapter, ev_entry_data)
                    ev_stop_required = assets == {"ev"} and reason in {
                        "ev_control_disabled",
                        "ev_allocation_expired",
                        "ev_power_feedback_unavailable",
                    }
                    if ev_stop_required and "ev_power_limit_entity" not in ev_state:
                        # Disabling control or expiring a charging lease requires
                        # a safe stop even when the saved baseline was active.
                        ev_result = await ev_adapter.async_restore()
                    elif isinstance(ev_command_entity_id, str) and ev_command_entity_id:
                        ev_result = await ev_adapter.async_restore(
                            ev_state,
                            command_entity_id=ev_command_entity_id,
                        )
                    elif ev_state:
                        ev_result = await ev_adapter.async_restore(ev_state)
                    else:
                        # A persisted reservation can outlive its ownership write
                        # after an interrupted manual start. It remains evidence
                        # of possible charger load and requires a confirmed stop.
                        ev_result = await ev_adapter.async_restore()
                except Exception:  # noqa: BLE001 - restoration must continue for the other assets.
                    restore_failed = True
                    reasons.append("ev_restore_exception")
                    failed_assets.add("ev")
                    self._retain_ev_grid_reservation_when_unloaded()
                else:
                    restore_active_baseline = not ev_stop_required and _restored_ev_baseline_is_active(ev_state)
                    release_native = "ev_power_limit_entity" in ev_state
                    if release_native and _ev_result_proves_safe(ev_result):
                        native_release = _NativeEVRelease(
                            ev_adapter,
                            ev_result,
                            ev_result.stopped_at or dt_util.utcnow(),
                            len(results),
                            len(reasons),
                            restore_active_baseline,
                        )
                    elif not release_native and _ev_result_proves_safe(ev_result):
                        try:
                            await self._async_end_ev_exposure(safe_stop_confirmed=True)
                        except Exception as error:
                            ev_save_error = error
                    results.append(ev_result)
                    reasons.append(ev_result.reason)
                    if not ev_result.applied:
                        restore_failed = True
                        failed_assets.add("ev")
                        self._retain_ev_grid_reservation_when_unloaded()
                    elif native_release is None:
                        for key in _EV_OWNERSHIP_KEYS:
                            remaining_ownership.pop(key, None)
                        if restore_active_baseline:
                            self._retain_external_ev_grid_reservation(
                                ev_entry_data,
                                capacity_inputs=ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY),
                            )
                        else:
                            self._release_ev_grid_reservation()

            restore_hvac = restore_hvac and self.hvac_restore_guard()
            if restore_hvac and (hvac_state or hvac_zone_state or hvac_control):
                try:
                    from .daikin_memory import owned_control_data

                    adapter = DaikinHVACAdapter(self.hass, owned_control_data(self.entry_data, hvac_control))
                    adapter.set_zone_control_context(dict(self.options), hvac_control)
                    adapter.set_main_state_persistence_callback(self._async_persist_provisional_hvac_main_state)
                    pending_hvac_desired_state: dict[str, Any] = {
                        "restore_zones": hvac_zone_state,
                        "restore_main": hvac_main_state,
                    }
                    self.pending_hvac_desired_state = pending_hvac_desired_state
                    self._configure_pending_hvac_adapter(
                        adapter,
                        pending_hvac_desired_state,
                    )
                    try:
                        hvac_result = (
                            await adapter.async_restore(
                                hvac_state,
                                hvac_zone_state,
                                hvac_main_state,
                            )
                            if hvac_main_state
                            else await adapter.async_restore(hvac_state, hvac_zone_state)
                            if hvac_zone_state
                            else await adapter.async_restore(hvac_state)
                        )
                    finally:
                        self.pending_hvac_desired_state = None
                except Exception:  # noqa: BLE001 - restoration must continue for the other assets.
                    main_state_superseded = pending_hvac_desired_state.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) is True
                    superseded_zone_entity_ids = {
                        str(entity_id)
                        for entity_id in pending_hvac_desired_state.get(
                            _PENDING_HVAC_MANUAL_ZONE_IDS_KEY,
                            [],
                        )
                        if str(entity_id)
                    }
                    if main_state_superseded or superseded_zone_entity_ids:
                        # Do not let the safe-state exception path reintroduce
                        # snapshots already superseded by a user while another
                        # asset is still due to be restored.
                        await self.async_persist_hvac_manual_supersessions(
                            main_state_superseded,
                            superseded_zone_entity_ids,
                        )
                        if main_state_superseded:
                            hvac_main_state = {}
                            hvac_control.pop(
                                _HVAC_MAIN_STATE_OWNERSHIP_KEY,
                                None,
                            )
                        for entity_id in superseded_zone_entity_ids:
                            hvac_zone_state.pop(entity_id, None)
                    restore_failed = True
                    reasons.append("hvac_restore_exception")
                    failed_assets.add("daikin")
                    retained_hvac_control = dict(hvac_control)
                    retained_hvac_control["zone_states"] = hvac_zone_state
                    retained_hvac_control["required_evidence_lost"] = "hvac_release_failed"
                    remaining_ownership["hvac_control"] = retained_hvac_control
                else:
                    results.append(hvac_result)
                    reasons.append(hvac_result.reason)
                    if getattr(hvac_result, "rollback_succeeded", hvac_result.applied) is True:
                        for key in (
                            "climate_automations",
                            "hvac_control",
                            "planner_takeover_started_at",
                            "planner_hvac_action_expires_at",
                        ):
                            remaining_ownership.pop(key, None)
                    else:
                        restore_failed = True
                        failed_assets.add("daikin")
                        saved_automation_result = getattr(hvac_result, "saved_automation_states", None)
                        unresolved_automations = dict(
                            hvac_state if saved_automation_result is None else saved_automation_result
                        )
                        remaining_ownership.pop("climate_automations", None)
                        if unresolved_automations:
                            remaining_ownership["climate_automations"] = unresolved_automations
                        saved_zone_result = getattr(hvac_result, "saved_zone_states", None)
                        unresolved_zones = dict(hvac_zone_state if saved_zone_result is None else saved_zone_result)
                        for entity_id in {
                            str(entity_id)
                            for entity_id in pending_hvac_desired_state.get(
                                _PENDING_HVAC_MANUAL_ZONE_IDS_KEY,
                                [],
                            )
                            if str(entity_id)
                        }:
                            unresolved_zones.pop(entity_id, None)
                        retained_hvac_control = dict(hvac_control)
                        retained_hvac_control["zone_states"] = unresolved_zones
                        saved_main_result = getattr(hvac_result, "saved_main_state", None)
                        main_state_superseded = (
                            pending_hvac_desired_state.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) is True
                        )
                        unresolved_main_state = dict(
                            {}
                            if main_state_superseded
                            else hvac_main_state
                            if saved_main_result is None
                            else saved_main_result
                        )
                        if unresolved_main_state:
                            retained_hvac_control[_HVAC_MAIN_STATE_OWNERSHIP_KEY] = unresolved_main_state
                        else:
                            retained_hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
                        retained_hvac_control.pop("main_state_committed", None)
                        retained_hvac_control["required_evidence_lost"] = "hvac_release_failed"
                        remaining_ownership["hvac_control"] = retained_hvac_control

            if restore_enphase and (
                enphase_owned
                or (assets is None and _device_control_disabled_reason(ActionAsset.ENPHASE, self.options) is None)
            ):
                # Recorded ownership still needs restoration after control is
                # disabled. The unowned configured fallback requires profile
                # control authority, including during startup and reloads.
                try:
                    enphase_adapter = EnphaseProfileAdapter(self.hass, self.entry_data)
                    saved_enphase_profile = ownership.get("enphase_profile")
                    restore_profile = getattr(enphase_adapter, "async_restore_profile", None)
                    record = enphase_end_record(ownership)
                    profile_attempt.watch(enphase_adapter, ai=record is not None)
                    guarded = pending_profile_guard(ownership, enphase_adapter, restoring=True)
                    if guarded is not None:
                        enphase_result = guarded
                    elif record is not None and isinstance(saved_enphase_profile, str):
                        target, service = enphase_adapter.profile_target()
                        feedback = enphase_adapter.observed_state(target)
                        settled_baseline = False
                        if (
                            feedback is not None
                            and feedback.state == saved_enphase_profile
                            and (reserved := timestamp(record.get("reserved_at"))) is not None
                        ):
                            settled_baseline = feedback.last_reported >= reserved + configured_window(
                                ActionAsset.ENPHASE,
                                self.options,
                            )
                        if (
                            feedback is None
                            or target != record.get("entity_id")
                            or service != record.get("service")
                            or (
                                feedback.state != record.get("profile")
                                and record.get("confirmed") is not True
                                and not settled_baseline
                            )
                        ):
                            enphase_result = EnphaseCommandResult(
                                False,
                                "enphase_owned_profile_unverified",
                                {},
                                {},
                                None,
                                False,
                            )
                        elif feedback.state != record.get("profile"):
                            enphase_result = EnphaseCommandResult(
                                True,
                                PROFILE_SUPERSEDED,
                                {},
                                {},
                                None,
                                False,
                            )
                        else:
                            enphase_result = await enphase_adapter.async_restore_profile(saved_enphase_profile)
                    elif isinstance(saved_enphase_profile, str) and callable(restore_profile):
                        enphase_result = await restore_profile(saved_enphase_profile)
                    else:
                        enphase_result = await enphase_adapter.async_restore_ai()
                except Exception:  # noqa: BLE001 - restoration must preserve retry state.
                    restore_failed = True
                    reasons.append("enphase_restore_exception")
                    failed_assets.add("enphase")
                else:
                    results.append(enphase_result)
                    reasons.append(enphase_result.reason)
                    profile_attempt.complete(enphase_result)
                    if enphase_result.applied or enphase_result.reason == PROFILE_SUPERSEDED:
                        clear_profile_ownership(remaining_ownership)
                    elif enphase_owned or (
                        "not_configured" not in enphase_result.reason
                        and not (
                            reason in _UNOWNED_ENPHASE_STARTUP_RESTORE_REASONS
                            and enphase_result.reason in _UNAVAILABLE_ENPHASE_FALLBACK_REASONS
                        )
                    ):
                        restore_failed = True
                        failed_assets.add("enphase")

        if hvac_in_scope and not restore_hvac:
            attempted_assets.discard("daikin")
            if hvac_state or hvac_control:
                reasons.append("manual_hvac_handoff_pending")
                failed_assets.add("daikin")
                restore_failed = True

        # Ownership metadata that cannot represent a pending device restore can
        # always be released. Device baselines above are retained until their
        # corresponding adapter confirms restoration.
        if restore_hvac and not hvac_state and not hvac_zone_state and not hvac_control:
            for key in (
                "planner_takeover_started_at",
                "planner_hvac_action_expires_at",
                "manual_hvac_override_expires_at",
            ):
                remaining_ownership.pop(key, None)
        if restore_ev and not ev_state and not has_ev_reservation:
            for key in _EV_OWNERSHIP_KEYS:
                remaining_ownership.pop(key, None)

        try:
            await self.async_persist_ev_grid_reservation()
        except Exception as error:
            # Release the other devices through their own safety and persistence gates.
            ev_save_error = ev_save_error or error
        export_result = None
        if restore_export and self.hass is not None and ownership.get(EXPORT_ASSET, {}).get("baseline"):
            export_result, export_reason, _sent = await ExportLimitControl(
                self.hass,
                self.store,
                self.entry_data,
                options=self.options,
                read_cooldown_options=self.export_cooldown_options,
            ).restore(now)
            reasons.append(export_reason)
            if export_result == OutcomeResult.FAILED:
                restore_failed = True
                failed_assets.add(EXPORT_ASSET)
            elif export_result == OutcomeResult.PENDING:
                pending_assets.add(EXPORT_ASSET)
            remaining_ownership.pop(EXPORT_ASSET, None)
            current_export = self.store.data.get("ownership", {}).get(EXPORT_ASSET)
            if current_export:
                remaining_ownership[EXPORT_ASSET] = current_export
        if restore_export and not ownership.get(EXPORT_ASSET, {}).get("baseline"):
            remaining_ownership.pop(EXPORT_ASSET, None)
        if restore_hvac and isinstance(remaining_ownership.get("hvac_control"), dict):
            copy_off_start_recovery(
                remaining_ownership["hvac_control"],
                self.store.data.get("ownership", {}).get("hvac_control"),
            )
            copy_pending_confirmation(
                remaining_ownership["hvac_control"],
                self.store.data.get("ownership", {}).get("hvac_control"),
            )
        if native_release is not None:
            ev_adapter = native_release.adapter
            restore_active_baseline = native_release.restore_active_baseline

            settled = False
            ev_result = native_release.result
            if ev_save_error is None:
                try:
                    ev_result, settled = await self._async_publish_native_ev_stop(
                        ev_adapter,
                        native_release.result,
                        ev_state,
                        native_release.stopped_at,
                        retain_external=restore_active_baseline,
                    )
                except Exception as error:
                    ev_save_error = error
            if ev_save_error is not None and not settled:
                ev_result = ev_adapter.revalidate_native_restore(ev_result, ev_state)
                if ev_result.applied:
                    ev_result = replace(ev_result, applied=False, reason="ev_restore_retry_needed")
            if settled:
                if ev_result.applied and restore_active_baseline:
                    self._retain_external_ev_grid_reservation(
                        ev_entry_data,
                        capacity_inputs=ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY),
                    )
                    try:
                        await self.async_persist_ev_grid_reservation()
                    except Exception as error:
                        ev_save_error = error
                elif ev_result.applied:
                    self._release_ev_grid_reservation()
                self._session_limit = None
                self._clear_meter_start()
                if callable(self.ev_allocation_deadline_callback):
                    self.ev_allocation_deadline_callback(None)
                if ev_result.applied:
                    for key in _EV_OWNERSHIP_KEYS:
                        remaining_ownership.pop(key, None)
            if not ev_result.applied:
                results[native_release.result_index] = ev_result
                reasons[native_release.reason_index] = ev_result.reason
                restore_failed = True
                failed_assets.add("ev")
                self._retain_ev_grid_reservation_when_unloaded()
                try:
                    await self.async_persist_ev_grid_reservation()
                except Exception as error:
                    ev_save_error = ev_save_error or error
            # Merge other device outcomes without restoring untouched ownership fields.
            live_ownership = dict(self.store.data.get("ownership", {}))
            for key in ownership.keys() - remaining_ownership.keys():
                live_ownership.pop(key, None)
            live_ownership.update(
                {key: value for key, value in remaining_ownership.items() if ownership.get(key, _MISSING) != value}
            )
            remaining_ownership = live_ownership
        restore_command_sent = None
        if restore_ev and "ev" not in failed_assets:
            await clear_green_hold(self.store)
            if self.store.data.get("ev_native_mode"):
                release = await self._async_release_native_mode(command_guard)
                restore_command_sent = release.command_sent or any(r.command_sent for r in results)
                if not release.applied:
                    restore_failed = True
                    failed_assets.add("ev")
                    reasons.append(release.reason)
        if profile_attempt.outcome is None:
            await self.store.async_save_ownership(remaining_ownership)
        else:
            # Acknowledgement and accounting share one durable generation.
            # An audit write must not replay completed device restores.
            async with self.store.async_delay_save():
                await self.store.async_save_ownership(remaining_ownership)
                await profile_attempt.async_record(self.store)
        pre_state: dict[str, Any] = {}
        post_state: dict[str, Any] = {}
        for result in results:
            pre_state.update(result.pre_state)
            post_state.update(result.post_state)
        if not remaining_ownership:
            ownership_status = "cleared"
        elif remaining_ownership == ownership:
            ownership_status = "retained"
        else:
            ownership_status = "partially_cleared"
        post_state["ownership"] = ownership_status
        post_state["remaining_ownership"] = sorted(remaining_ownership)
        outcome = ActionOutcome(
            action_id="restore_safe_state",
            attempted_at=now,
            result=(
                OutcomeResult.FAILED
                if restore_failed
                else OutcomeResult.PENDING
                if pending_assets
                else OutcomeResult.RESTORED
            ),
            reason=":".join(reasons),
            pre_state=pre_state,
            post_state=post_state,
            plan_id="manual",
            service_target="restore_safe_state",
            command_sent=restore_command_sent,
        )
        await self.store.async_add_outcome(outcome)
        notification_scope = None if assets is None else next(iter(assets))
        if (
            reason == "ai_control_window_ended"
            and outcome.result == OutcomeResult.RESTORED
            and notification_scope in {"ev", "daikin"}
            and results
        ):
            await self.store.async_add_outcome(
                replace(
                    outcome,
                    action_id=f"{notification_scope}-ai-closeout-{now.isoformat()}",
                    plan_id="ai_closeout",
                    asset=notification_scope,
                    kind="restore_ai_control",
                )
            )
        await self._async_notify_restore(
            outcome,
            scope=notification_scope,
            restored_assets=attempted_assets - failed_assets - pending_assets,
            unresolved_assets=failed_assets | pending_assets,
        )
        if ev_save_error is not None:
            raise ev_save_error
        return outcome

    async def _async_publish_native_ev_stop(
        self,
        adapter: EVChargerAdapter,
        result: EVCommandResult,
        saved_state: dict[str, Any],
        stopped_at: datetime,
        *,
        retain_external: bool = False,
        release_capacity_on_stop: bool = False,
    ) -> tuple[EVCommandResult, bool]:
        """Publish stop bookkeeping and, when the cap is restored, native ownership release."""
        candidate = result
        evidence = adapter.native_restore_stop_evidence()
        if evidence is None:
            return adapter.revalidate_native_restore(result, saved_state), False
        stopped_at = evidence.settlement_time(stopped_at)
        activity_at = evidence.activity_at

        def stage() -> dict[str, Any]:
            changes: dict[str, Any] = {}
            if candidate.applied:
                changes["ownership"] = {
                    key: value
                    for key, value in self.store.data.get("ownership", {}).items()
                    if key not in _EV_OWNERSHIP_KEYS
                }
            if not retain_external and (candidate.applied or release_capacity_on_stop):
                changes["ev_grid_reservation"] = {"active": False}
            if (limits := self._confirmed_ev_stop_limits(stopped_at)) is not None:
                changes["command_rate_limits"] = limits
            if (telemetry := self._settled_ev_exposure(stopped_at)) is not None:
                changes["ev_telemetry"] = telemetry
            return changes

        def is_current() -> bool:
            current = adapter.native_restore_stop_evidence()
            return (
                current is not None
                and current.activity_at == activity_at
                and current.settlement_time(stopped_at) == stopped_at
                and (not candidate.applied or adapter.native_restore_limit_is_current(saved_state))
            )

        if await self.store.async_publish_ev_release(stage, is_current):
            return result, True
        candidate = adapter.revalidate_native_restore(result, saved_state)
        latest = adapter.native_restore_stop_evidence()
        if _ev_result_proves_safe(candidate) and latest is not None:
            activity_at = latest.activity_at
            stopped_at = latest.settlement_time(stopped_at)
            # Restage once with current bookkeeping if evidence changed during the save.
            if await self.store.async_publish_ev_release(stage, is_current):
                return candidate, True
            candidate = adapter.revalidate_native_restore(candidate, saved_state)
        if candidate.applied:
            candidate = replace(candidate, applied=False, reason="ev_restore_retry_needed")
        return candidate, False

    async def _async_settle_native_stop(
        self,
        adapter: EVChargerAdapter,
        result: EVCommandResult,
        saved_state: dict[str, Any],
        *,
        release_capacity_on_stop: bool = False,
    ) -> tuple[EVCommandResult, bool]:
        stopped_at = result.stopped_at or dt_util.utcnow()
        try:
            await self.async_persist_ev_grid_reservation()
            updated, settled = await self._async_publish_native_ev_stop(
                adapter,
                result,
                saved_state,
                stopped_at,
                release_capacity_on_stop=release_capacity_on_stop,
            )
        except (Exception, asyncio.CancelledError):
            try:
                await self.async_persist_ev_grid_reservation()
            except Exception:  # Keep the original failure and retain dirty evidence for recovery.
                _LOGGER.exception("Could not persist the retained EV grid reservation")
            raise
        if settled:
            if updated.applied or release_capacity_on_stop:
                self._release_ev_grid_reservation()
            self._session_limit = None
            self._clear_meter_start()
            if callable(self.ev_allocation_deadline_callback):
                self.ev_allocation_deadline_callback(None)
        return updated, settled

    async def _async_settle_guarded_cap_stop(
        self,
        adapter: EVChargerAdapter,
        result: EVCommandResult,
    ) -> tuple[EVCommandResult, bool]:
        """Admit a metered start compensation through the native stop ledger."""
        if result.applied or result.safe_state_confirmed is not True:
            return result, False
        saved = (
            result.post_state
            if result.power_limit_superseded
            else self.store.data.get("ownership", {}).get("ev_smart_charging_state", {})
        )
        stop = replace(result, applied=result.rollback_succeeded is True)
        updated, settled = await self._async_settle_native_stop(adapter, stop, saved, release_capacity_on_stop=True)
        if settled:
            self.ev_start_feedback_expected_until = None
        return replace(result, safe_state_confirmed=settled, rollback_succeeded=settled and updated.applied), settled

    def _dry_off_start_finished(self) -> bool:
        """Verify the provisional start before retiring its Dry-only release."""
        control = self.store.data.get("ownership", {}).get("hvac_control", {})
        if (
            self.hass is None
            or control.get("main_state_committed") is not True
            or control.get("required_evidence_lost")
        ):
            return False
        head = available_state(self.hass, self.entry_data.get(CONF_DAIKIN_CLIMATE))
        return (
            head is not None
            and head.state in {"heat", "cool"}
            and not CapabilityDiscovery(
                self.hass,
                self.entry_data,
                self.options,
                hvac_desired_state={"configured_zones_only": True},
            ).synchronized_takeover_issues()
        )

    async def _async_reject_live_dry_takeover(self, action: PlanAction, now: datetime, plan_id: str) -> bool:
        """Preserve a live Dry block ahead of the remaining HVAC admission checks."""
        if self.hass is None:
            return False
        issues = CapabilityDiscovery(
            self.hass,
            self.entry_data,
            self.options,
            hvac_desired_state=action.desired_state,
        ).dry_takeover_issues()
        if not issues:
            self.log_dry_takeover_transition(False)
            return False
        await self._async_record_capability_refusal(action, now, plan_id, issues)
        return True

    async def _async_record_capability_refusal(
        self,
        action: PlanAction,
        now: datetime,
        plan_id: str,
        issues: list[str],
    ) -> None:
        """Audit the current capability rejection before attempting a command."""
        dry_mode_blocked = HVAC_DRY_ZONE_TARGETS_ABSENT in issues
        if dry_mode_blocked:
            self.log_dry_takeover_transition(True)
        await self.store.async_add_outcome(
            self._action_outcome(
                action,
                now,
                result=OutcomeResult.REJECTED,
                reason=",".join(issues),
                pre_state={},
                post_state={},
                plan_id=plan_id,
                command_sent=False if dry_mode_blocked else None,
                capability_issues=tuple(issues) if dry_mode_blocked else (),
            )
        )

    def _action_outcome(
        self,
        action: ControlAction,
        attempted_at: datetime,
        *,
        result: OutcomeResult,
        reason: str,
        pre_state: dict[str, Any],
        post_state: dict[str, Any],
        plan_id: str,
        ev_entry_data: dict[str, Any] | None = None,
        command_sent: bool | None = None,
        capability_issues: tuple[str, ...] = (),
        ev_start_dispatched_at: datetime | None = None,
    ) -> ActionOutcome:
        """Return an outcome enriched for the execution audit trail."""
        service_target = (
            _ev_command_entity_for_action(
                action,
                ev_entry_data or self._ev_entry_data_for_action(action),
            )
            if action.asset == ActionAsset.EV
            else _service_target_for_action(action, self.entry_data)
        )
        return ActionOutcome(
            action_id=action.action_id,
            attempted_at=attempted_at,
            result=result,
            reason=reason,
            pre_state=pre_state,
            post_state=post_state,
            plan_id=plan_id,
            asset=str(action.asset),
            kind=str(action.kind),
            service_target=service_target,
            desired_state=dict(action.desired_state),
            command_sent=command_sent,
            capability_issues=list(capability_issues),
            ev_start_dispatched_at=ev_start_dispatched_at,
            decision_source="ai" if AI_END in action.desired_state else None,
        )

    async def async_execute_export_limit(
        self,
        action: PlanAction,
        now: datetime,
        *,
        plan_id: str | None = None,
        retry: dict[str, Any] | None = None,
        dispatch_guard: Callable[[], str | None] | None = None,
        retry_apply: RetryApply | None = None,
    ) -> tuple[OutcomeResult, str, bool]:
        """Run a tariff transition through the same production and dispatch gates."""
        reason = self._export_limit_rejection_reason(action, now)
        result, sent = OutcomeResult.REJECTED, False
        lease_reserved = False
        if reason is None and (
            AI_END in action.desired_state or has_ai_end(self.store.data.get("ownership", {}), action.asset)
        ):
            reason = ai_acquisition_rejection(action, now, self.options)
            if reason is None and dispatch_guard is not None:
                reason = dispatch_guard()
            if reason is None:
                lease_reserved = await async_reserve_end(self, action, now, retry=retry is not None)
                if not lease_reserved:
                    reason = "ai_control_window_reserved"
        if reason is None:
            assert self.hass is not None
            mapped_target = self.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)

            def recheck() -> str | None:
                if self.entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY) != mapped_target:
                    return "export_limit_target_changed"
                current = dt_util.utcnow()
                if (
                    AI_END in action.desired_state
                    and not action.execute_not_before <= current < action.execute_not_after
                ):
                    return "action_outside_execution_window"
                return (
                    (dispatch_guard() if dispatch_guard else None)
                    or ai_acquisition_rejection(action, current, self.options)
                    or self._export_limit_rejection_reason(action, current)
                )

            result, reason, sent = await ExportLimitControl(
                self.hass,
                self.store,
                self.entry_data,
                recheck,
                options=self.options,
                read_cooldown_options=self.export_cooldown_options,
            ).execute(action, now, retry=retry, retry_apply=retry_apply)
        if lease_reserved and not sent:
            await async_discard_unsent_end(self, action, now)
        if sent:
            await self._async_record_command_attempt(action, now)
        if result != OutcomeResult.PENDING and not (sent and result == OutcomeResult.FAILED):
            await self.store.async_add_outcome(
                self._action_outcome(
                    action,
                    now,
                    result=result,
                    reason=reason,
                    pre_state={},
                    post_state={},
                    plan_id=plan_id or action.plan_id,
                    command_sent=sent,
                )
            )
        return result, reason, sent

    def _export_limit_rejection_reason(self, action: PlanAction, now: datetime) -> str | None:
        """Revalidate policy authority again after the durability await."""
        if self.export_write_blocked():
            return "export_limit_retry_interrupted"
        reason = self._control_rejection_reason(action, now) or self._rate_limit_reason(action, now)
        if not self.options.get(CONF_PLANNER_ENABLED):
            return "planner_disabled"
        if self.options.get(CONF_DRY_RUN):
            return "dry_run"
        if self.hass is None:
            return "home_assistant_unavailable"
        current = export_limit_evidence(self.hass, self.entry_data, self.options, now)
        if not current["ready"]:
            return reason or str(current["reason"])
        if not matches_export_tariff(action.desired_state, current["blocks"]):
            return reason or "export_tariff_changed"
        return reason

    def _rate_limit_reason(self, action: ControlAction, now: datetime) -> str | None:
        """Return a rejection reason when an action is inside the command cooldown."""
        if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
            # ExportLimitControl reserves a durable upstream identity budget,
            # including restoration and observation of delayed confirmations.
            return None
        cooldown_seconds = int(self.options.get(CONF_COMMAND_RATE_LIMIT_SECONDS, 0) or 0)
        if action.asset == ActionAsset.EV and action.desired_state.get("power_limit"):
            cooldown_seconds = max(cooldown_seconds, 60)
        if cooldown_seconds <= 0:
            return None
        last_attempts = dict(self.store.data.get("command_rate_limits", {}))
        attempted_at = parse_datetime(last_attempts.get(_command_rate_limit_key(action)))
        if attempted_at is None:
            return None
        if now < attempted_at + timedelta(seconds=cooldown_seconds):
            return "device_command_rate_limited"
        return None

    def _control_rejection_reason(self, action: ControlAction, now: datetime) -> str | None:
        """Return production-control rejection reason for active device commands."""
        climate_rejection = command_rejection(
            self.hass,
            self.entry_data,
            self.options,
            dict(self.store.data.get("climate_engine", {})),
            action.desired_state,
            now,
            hvac_control=self.store.data.get("ownership", {}).get("hvac_control"),
        )
        if climate_rejection is not None:
            return climate_rejection
        safety_ev_stop = _ev_action_is_safety_stop(action)
        owned_safety_stop = _ev_action_is_owned_safety_stop(action)
        pause = self.store.data.get("control_pause")
        pause_reason = _pause_rejection_reason(pause, action, now)
        if pause_reason is not None and (
            not safety_ev_stop or (owned_safety_stop and ev_stop_failure_paused(pause, now))
        ):
            return pause_reason
        if owned_safety_stop and (
            _ev_safety_stop_attempt_limit_reached(
                self.store.data.get("execution_audit"),
                now,
            )
            or _ev_safety_stop_block_active(
                self.store.data.get("command_rate_limits"),
                now,
            )
        ):
            return "ev_safety_stop_retry_limit_reached"
        if safety_ev_stop and _ev_safety_stop_backoff_active(
            self.store.data.get("execution_audit"),
            now,
            limits=self.store.data.get("command_rate_limits"),
        ):
            return "ev_control_paused"
        if not owned_safety_stop:
            production = parse_production_state(self.store.data.get("production"))
            if not production.armed or not self.operator_arm_confirmed():
                return "production_gate_not_armed"
            if production.dry_run_evidence_fingerprint != production_evidence_fingerprint(
                self.entry_data,
                self.options,
            ):
                return "production_evidence_contract_changed"
            if production.dry_run_ready_cycles < DRY_RUN_READY_CYCLES_REQUIRED:
                return "production_dry_run_evidence_incomplete"
            device_reason = _device_control_disabled_reason(action.asset, self.options)
            if device_reason is not None:
                return device_reason
        hvac_continuation = bool(
            action.asset == ActionAsset.DAIKIN
            and action.desired_state.get("phase") in {"preconditioning", "pre_peak_coast", "peak_coast"}
            and dict(self.store.data.get("ownership", {})).get("hvac_control")
        )
        # A refresh can calculate another adjustment while the first current
        # is still awaiting confirmation. Honour the hold saved under the
        # command lock before reserving or writing that queued adjustment.
        desired = action.desired_state
        held = self.store.data.get("ev_green_runtime", {})
        if (
            action.asset == ActionAsset.EV
            and not safety_ev_stop
            and _ev_action_wants_power(action)
            and desired.get("vehicle_mode") == GREEN
            and desired.get("green_adjustment")
            and (limit := desired.get("power_limit"))
            and held.get("key") == desired.get("vehicle_key")
            and held.get("entity") == limit.get("entity_id")
            and held.get("amps") != limit.get("value")
            and (timestamp(held.get("until")) or now) > now
        ):
            return "green_holding"
        if not safety_ev_stop and not hvac_continuation and not action.desired_state.get("green_adjustment"):
            cap_reason = _daily_action_cap_reason(
                action.asset,
                self.options,
                budget_history(self.store.data),
                now,
            )
            if cap_reason is not None:
                return cap_reason
        return None

    async def _async_record_command_attempt(self, action: ControlAction, attempted_at: datetime) -> None:
        """Persist the latest command attempt timestamp for rate limiting."""
        limits = dict(self.store.data.get("command_rate_limits", {}))
        limits[_command_rate_limit_key(action)] = attempted_at
        await self.store.async_save_command_rate_limits(limits)

    async def _async_record_ev_safety_stop_failure(
        self,
        attempted_at: datetime,
        *,
        retry_limit_reached: bool,
    ) -> None:
        """Persist EV safety-stop backoff independently of shared pause and bounded audit state."""
        limits = dict(self.store.data.get("command_rate_limits", {}))
        limits[_EV_SAFETY_STOP_FAILED_AT_KEY] = attempted_at
        if retry_limit_reached:
            limits[_EV_SAFETY_STOP_BLOCKED_UNTIL_KEY] = attempted_at + EV_SAFETY_STOP_RETRY_WINDOW
        await self.store.async_save_command_rate_limits(limits)

    async def _async_pause_asset_control(
        self,
        asset: ActionAsset,
        now: datetime,
        reason: str,
        duration: timedelta,
        *,
        safety_stop_failure: bool = False,
    ) -> None:
        """Pause one asset after failed or conflicting active control."""
        pause = {
            "active": True,
            "assets": [str(asset)],
            "until": now + duration,
            "reason": reason,
        }
        if safety_stop_failure:
            pause["safety_stop_failure"] = True
        pause = update_control_pause(self.store.data.get("control_pause"), now, add=pause)
        save_pause = getattr(self.store, "async_save_control_pause", None)
        if callable(save_pause):
            await save_pause(pause)
        else:
            self.store.data["control_pause"] = pause

    def _observed_conflict_reason(self, action: ControlAction, now: datetime) -> str | None:
        """Return a conflict reason when another automation appears to have changed planner-owned state."""
        if self.hass is None:
            return None
        persistent_power_control = bool(
            action.asset == ActionAsset.EV
            and self.entry_data.get("ev_power_limit_entity")
            and self.store.data.get("ownership", {}).get("ev_smart_charging_state")
        )
        target = (
            _ev_command_entity_for_action(action, self.entry_data)
            if action.asset == ActionAsset.EV
            else _service_target_for_action(action, self.entry_data)
        )
        entity_id = _entity_id_from_service_target(target)
        if not entity_id:
            return None
        recent = _latest_applied_audit_for_asset(
            self.store.data.get("execution_audit"),
            action.asset,
            now,
            persistent=persistent_power_control,
            selector=entity_id if action.asset == ActionAsset.ENPHASE else None,
        )
        if recent is None:
            return None
        post_state = dict(recent.get("post_state", {}))
        if action.asset == ActionAsset.EV and _ev_action_wants_power(action):
            power_id = self.entry_data.get("ev_power_limit_entity")
            expected_power = action.desired_state.get("observed_amps", post_state.get("ev_power_limit_entity"))
            actual_power = self.hass.states.get(power_id) if power_id else None
            if (
                expected_power is not None
                and actual_power is not None
                and not native_limit_value_matches(actual_power, finite(expected_power))
            ):
                return "external_ev_power_limit_conflict"

        if action.asset == ActionAsset.ENPHASE:
            state = self.hass.states.get(entity_id)
            if state is None:
                return None
            observed = str(getattr(state, "state", "") or "")
            prior = recent.get("desired_state")
            expected = (
                post_state.get(CONF_ENPHASE_PROFILE)
                or post_state.get("current_profile")
                or post_state.get("profile")
                or (prior.get("profile") if isinstance(prior, dict) else None)
            )
            if expected and observed != str(expected):
                return "external_enphase_profile_conflict"
        recent_desired_state = recent.get("desired_state")
        if not isinstance(recent_desired_state, dict):
            recent_desired_state = {}
        recent_kind = str(recent.get("kind", ""))
        recent_ev_wanted_power = recent_kind == str(ActionKind.EV_START) or (
            recent_kind == str(ActionKind.EV_SCHEDULE)
            and (
                "charging_required_now" not in recent_desired_state
                or bool(recent_desired_state.get("charging_required_now"))
            )
        )
        recent_target = _entity_id_from_service_target(recent.get("service_target"))
        if (
            action.asset == ActionAsset.EV
            and _ev_action_wants_power(action)
            and recent_ev_wanted_power
            and recent_target == entity_id
        ):
            charging_feedback = (
                None if action.desired_state.get("keep_charger_on") else self.entry_data.get(CONF_EV_CHARGING)
            )
            state = self.hass.states.get(charging_feedback) if charging_feedback else None
            raw_state = getattr(state, "state", None)
            observed = str(raw_state or "").strip().lower()
            using_charging_feedback = (
                state is not None and raw_state is not None and observed not in STATE_UNKNOWN_VALUES
            )
            if not using_charging_feedback:
                if entity_id.partition(".")[0] not in {"input_boolean", "switch"}:
                    return None
                state = self.hass.states.get(entity_id)
                raw_state = getattr(state, "state", None)
                observed = str(raw_state or "").strip().lower()
                if state is None or raw_state is None or observed in STATE_UNKNOWN_VALUES:
                    return None
            stopped_states = {
                "off",
                "false",
                "0",
                "idle",
                "not_charging",
            }
            if using_charging_feedback:
                stopped_states.add("connected_not_charging")
            if observed in stopped_states:
                return "external_ev_charging_conflict"
        return None

    async def _async_green_feedback(self, action: ControlAction, applied: bool, reason: str) -> None:
        """Use the existing EV interruption alert for actionable control failures only."""
        invalid = action.desired_state.get("charging_reason") == "green_control_unavailable"
        self._green_failures = 0 if applied else self._green_failures + 1
        if (
            not self.options.get(CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED, True)
            or not invalid
            and self._green_failures < 2
        ):
            return
        message = (
            "Check the Enphase charger bindings, Charging Amps limits, measured power and native charging mode."
            if invalid
            else "Check the Enphase mode and charging feedback. "
            + f"Repeated attempts failed with {reason.replace('_', ' ')}."
        )
        await self._async_create_plan_fallback_notification(
            title=self._notification_title("EV charging needs attention"),
            message=message,
            notification_id=self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID),
        )

    async def _async_notify_ev_interrupted(self, reason: str) -> None:
        if not self.options.get(CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED, True):
            return
        await self._async_create_plan_fallback_notification(
            title=self._notification_title("EV charging paused"),
            message=(
                "Energy Planner stopped charging because the current control or capacity checks do not permit it. "
                f"Reason: {reason.replace('_', ' ')}. "
                "Check EV charging status and Plan health. Use Charge now for an explicit timed override; "
                "it bypasses economic scheduling but still requires valid capacity and charger evidence."
            ),
            notification_id=self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID),
        )

    async def async_notify_plan_fallback(self, plan: EnergyPlan, violations: list[str]) -> None:
        """Create persistent notifications for major plan fallback classes."""
        # Dismissals invalidate only their own signatures. A plan refresh
        # must retain the reason already shown for a pending restore.
        await self.async_resolve_restore_notifications()
        if not strict_bool(
            self.options.get(CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED),
            default=True,
        ):
            await self._async_dismiss_notifications(
                (
                    *self._plan_fallback_notification_ids(),
                    self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID),
                )
            )
            return
        clean_violations = _clean_reason_codes(violations)
        grid_violations = [
            code for code in clean_violations if code in {"grid_import_limit_exceeded", "grid_export_limit_exceeded"}
        ]
        if self._in_notification_grace_period():
            await self._async_dismiss_notifications(self._plan_fallback_notification_ids())
            return
        if plan.mode in {PlannerMode.DISABLED, PlannerMode.DRY_RUN}:
            await self._async_dismiss_notifications(
                (
                    *self._plan_fallback_notification_ids(),
                    self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID),
                )
            )
            return
        target_faults = HVAC_ROLLBACK_TARGET_FAULTS.intersection(plan.input_issues)
        details: dict[str, Any] = {}
        if target_faults and self.hass is not None:
            hvac = CapabilityDiscovery(self.hass, self.entry_data, self.options).inspect().hvac
            target_faults = HVAC_ROLLBACK_TARGET_FAULTS.intersection(hvac.issues)
            details = hvac.details
        if target_faults:
            affected = sorted(
                {
                    str(entity_id)
                    for key in ("main_target_unavailable", "zone_targets_unavailable")
                    for entity_id in details.get(key, [])
                }
            )
            affected_text = ", ".join(affected) if affected else "configured climate entities"
            await self._async_create_plan_fallback_notification(
                title=self._notification_title("climate rollback target unavailable"),
                message=(
                    "Climate actions were suppressed before execution because Energy Planner "
                    "cannot capture a finite rollback target for: "
                    f"{affected_text}. Restore the thermostat target. EV control remains independently eligible."
                ),
                notification_id=self._notification_id(_HVAC_CAPABILITY_NOTIFICATION_ID),
            )
        else:
            await self._async_dismiss_plan_fallback_notification(
                self._notification_id(_HVAC_CAPABILITY_NOTIFICATION_ID)
            )
        actionable_input_issues = _actionable_input_issues(
            [issue for issue in plan.input_issues if issue not in HVAC_ROLLBACK_TARGET_FAULTS or issue in target_faults]
        )
        if "input_health_unsafe" in violations and actionable_input_issues:
            await self._async_create_plan_fallback_notification(
                title=self._notification_title("configuration needs attention"),
                message=_plan_fallback_message(
                    plan,
                    "Automatic control is blocked because required configuration or mapped entities need attention.",
                    actionable_input_issues,
                ),
                notification_id=self._notification_id(_PLAN_UNSAFE_NOTIFICATION_ID),
            )
        else:
            await self._async_dismiss_plan_fallback_notification(self._notification_id(_PLAN_UNSAFE_NOTIFICATION_ID))
        if grid_violations:
            await self._async_create_plan_fallback_notification(
                title=self._notification_title("grid limit fallback"),
                message=_plan_fallback_message(
                    plan,
                    "The current plan would exceed a configured grid import/export hard limit.",
                    grid_violations,
                ),
                notification_id=self._notification_id(_GRID_LIMIT_NOTIFICATION_ID),
            )
        else:
            await self._async_dismiss_plan_fallback_notification(self._notification_id(_GRID_LIMIT_NOTIFICATION_ID))
        # Remove notifications created by releases that supported the retired
        # optimizer. This is intentionally cleanup-only and never creates one.
        await self._async_dismiss_plan_fallback_notification(self._notification_id(_RETIRED_FALLBACK_NOTIFICATION_ID))
        infeasible = next(
            (
                action
                for action in plan.actions
                if action.asset == ActionAsset.EV and action.desired_state.get("infeasible")
            ),
            None,
        )
        if self.options.get(CONF_EV_CONTROL_ENABLED, True) and infeasible is not None:
            await self._async_notify_ev_infeasible(infeasible)
        else:
            await self._async_dismiss_plan_fallback_notification(self._notification_id(_EV_INFEASIBLE_NOTIFICATION_ID))
        target_satisfied = any(
            action.asset == ActionAsset.EV
            and not action.desired_state.get("charging_required_now")
            and finite(action.desired_state.get("required_charge_percent")) == 0
            for action in plan.actions
        )
        if not self.options.get(CONF_EV_CONTROL_ENABLED, True) or target_satisfied:
            await self._async_dismiss_plan_fallback_notification(self._notification_id(_EV_INTERRUPTED_NOTIFICATION_ID))

    async def async_notify_startup_recovery_unsafe(self, reason: str) -> None:
        """Notify once when startup safety disarms retained automatic intent."""
        if self._in_notification_grace_period():
            return
        if reason in {HVAC_DRY_ZONE_TARGETS_ABSENT, "control_paused"}:
            await self.async_dismiss_startup_recovery_notification()
            return
        await self._async_create_plan_fallback_notification(
            title=self._notification_title("automatic control waiting for dependencies"),
            message=(
                f"Automatic control is waiting for {reason}. Ready areas can continue operating. "
                "Energy Planner will retry when inputs change and every 30 seconds."
            ),
            notification_id=self._notification_id(_STARTUP_RECOVERY_NOTIFICATION_ID),
        )

    async def async_dismiss_startup_recovery_notification(self) -> None:
        """Dismiss the deduplicated startup safety notification."""
        await self._async_dismiss_plan_fallback_notification(self._notification_id(_STARTUP_RECOVERY_NOTIFICATION_ID))

    def _in_notification_grace_period(self) -> bool:
        """Return whether startup warm-up should suppress fallback notifications."""
        return self.notification_grace_until is not None and dt_util.utcnow() < self.notification_grace_until

    async def async_resolve_restore_notifications(self, *assets: str, all_restored: bool = False) -> None:
        """Serialize recovery cleanup with planner refreshes and device commands."""
        async with self._restore_notification_lock:
            await self._async_reconcile_restore_notifications_locked(*assets, all_restored=all_restored)

    def _restore_notification_id(self, scope: str = "all") -> str:
        """Use the entry's combined alert ID unless a device scope is specified."""
        key = _RESTORE_NOTIFICATION_ID if scope == "all" else f"{_RESTORE_NOTIFICATION_ID}_{scope}"
        return self._notification_id(key)

    def _record_restore_failure(
        self,
        failures: dict[str, list[str]],
        scope: str,
        unresolved_assets: set[str] | None,
    ) -> None:
        """Merge failed assets and let a new incident replace unconfirmed cleanup."""
        if failures.get(scope) == []:
            self._plan_fallback_notification_signatures.pop(self._restore_notification_id(scope), None)
        failures[scope] = sorted(set(failures.get(scope, [])) | (unresolved_assets or {scope}))

    async def _async_reconcile_restore_notifications_locked(
        self,
        *assets: str,
        all_restored: bool = False,
        combined_failure: ActionOutcome | None = None,
        unresolved_assets: set[str] | None = None,
    ) -> None:
        """Retire confirmed recoveries and publish the current combined failure, if any."""
        failures = dict(self.store.data.get("restore_notification_failures", {}))
        updated = {scope: sorted(set(unresolved) - set(assets)) for scope, unresolved in failures.items()}
        pending_dismissals = {scope for scope, unresolved in updated.items() if scope != "all" and not unresolved}
        for asset in sorted(set(assets) | pending_dismissals):
            dismissed = await self._async_dismiss_plan_fallback_notification(self._restore_notification_id(asset))
            if dismissed:
                updated.pop(asset, None)
            else:
                # Empty scopes retain only notification cleanup, never device
                # command authority. Retry them after refresh or reload.
                updated[asset] = []
        if all_restored:
            updated["all"] = []
        if combined_failure is not None:
            # Store updates memory before flushing. Stage the matching reason
            # first so even an interrupted flush leaves a retryable warning.
            self._record_restore_failure(updated, "all", unresolved_assets)
            reason = combined_failure.reason
            retained = sorted(set(updated["all"]) - (unresolved_assets or set()) - {"all"})
            if retained:
                reason = f"unresolved_restore:{':'.join(retained)}:{reason}"
            self._pending_restore_message = _restore_notification_message(reason)
            await self.store.async_save_restore_notification_failures(updated)
            await self._async_publish_combined_restore(self._pending_restore_message)
            return
        remaining = updated.get("all")
        notification_id = self._restore_notification_id()
        if remaining == []:
            self._pending_restore_message = None
            if await self._async_dismiss_plan_fallback_notification(notification_id):
                updated.pop("all", None)
        elif remaining:
            message = self._pending_restore_message
            if remaining != failures.get("all") or (
                message is None and notification_id not in self._plan_fallback_notification_signatures
            ):
                message = _restore_notification_message("unresolved_restore:" + ":".join(remaining))
            if message is not None:
                await self._async_publish_combined_restore(message)
        if updated != failures:
            await self.store.async_save_restore_notification_failures(updated)

    async def _async_publish_combined_restore(self, message: str) -> None:
        """Keep the latest undelivered explanation in memory until delivery or recovery."""
        delivered = await self._async_create_plan_fallback_notification(
            title=self._notification_title("safe-state restore failed"),
            message=message,
            notification_id=self._restore_notification_id(),
        )
        self._pending_restore_message = None if delivered else message

    async def _async_notify_restore(
        self,
        outcome: ActionOutcome,
        *,
        scope: str | None = None,
        restored_assets: set[str] | None = None,
        unresolved_assets: set[str] | None = None,
    ) -> None:
        """Reconcile full and device-scoped alerts without hiding pending recovery."""
        async with self._restore_notification_lock:
            if restored_assets is None:
                restored_assets = (
                    (set(_RESTORE_ASSETS) if scope is None else {scope})
                    if (outcome.result == OutcomeResult.RESTORED)
                    else set()
                )
            await self._async_reconcile_restore_notifications_locked(
                *sorted(restored_assets),
                all_restored=scope is None and restored_assets == _RESTORE_ASSETS,
                combined_failure=outcome if scope is None and outcome.result == OutcomeResult.FAILED else None,
                unresolved_assets=unresolved_assets,
            )
            if outcome.result != OutcomeResult.FAILED or scope is None:
                return
            failures = dict(self.store.data.get("restore_notification_failures", {}))
            self._record_restore_failure(failures, scope, unresolved_assets)
            await self.store.async_save_restore_notification_failures(failures)
            await self._async_create_plan_fallback_notification(
                title=self._notification_title("safe-state restore failed"),
                message=_restore_notification_message(outcome.reason),
                notification_id=self._restore_notification_id(scope),
            )

    async def _async_notify_ev_infeasible(self, action: ControlAction) -> None:
        """Create a persistent notification for infeasible EV ready-by plans."""
        if (
            action.asset != ActionAsset.EV
            or not action.desired_state.get("infeasible")
            or action.desired_state.get("vehicle_mode")
            or not self.options.get(CONF_EV_CONTROL_ENABLED, True)
            or not strict_bool(self.options.get(CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED), default=True)
            or self._in_notification_grace_period()
        ):
            return
        evidence = action.desired_state.get("optimization", {})
        action_limited = evidence.get("search_status") == "ev_daily_action_cap_reached"
        summary = (
            "A charging schedule could reach the target, but the rolling 24-hour EV action limit blocks it. "
            f"Remaining actions: {evidence.get('remaining_actions')}; "
            f"configured limit: {evidence.get('action_limit')}. "
            "Adjust Maximum daily EV actions in Energy Planner settings under Safety and troubleshooting. "
            if action_limited
            else "The EV cannot reach the requested ready-by target with the current schedule. "
        )
        await self._async_create_plan_fallback_notification(
            title=self._notification_title("EV action limit reached" if action_limited else "EV target infeasible"),
            message=(
                summary
                + f"Planned target: {action.desired_state.get('target_soc_percent')}%. "
                + f"Ready by: {action.desired_state.get('ready_by', 'not configured')}."
            ),
            notification_id=self._notification_id(_EV_INFEASIBLE_NOTIFICATION_ID),
        )

    def _notification_id(self, base: str) -> str:
        """Return an ID isolated to this config entry."""
        return f"{base}_{self.entry_id}" if self.entry_id else base

    def _plan_fallback_notification_ids(self) -> tuple[str, ...]:
        """Return all stable fallback IDs isolated to this config entry."""
        return tuple(
            self._notification_id(notification_id)
            for notification_id in (*_PLAN_FALLBACK_NOTIFICATION_IDS, _RETIRED_FALLBACK_NOTIFICATION_ID)
        )

    def _notification_title(self, suffix: str) -> str:
        """Return a title that identifies the planner instance."""
        if self.entry_title:
            return f"{self.entry_title}: {suffix}"
        return f"Energy Planner {suffix}"

    async def _async_create_plan_fallback_notification(
        self,
        *,
        title: str,
        message: str,
        notification_id: str,
    ) -> bool:
        """Create or update a fallback notification only when its content changes."""
        signature = (title, message)
        if self._plan_fallback_notification_signatures.get(notification_id) == signature:
            return True
        created = await self._async_create_notification(
            title=title,
            message=message,
            notification_id=notification_id,
        )
        if created:
            self._plan_fallback_notification_signatures[notification_id] = signature
        return created

    async def _async_dismiss_plan_fallback_notification(self, notification_id: str) -> bool:
        """Dismiss a fallback notification and allow a later recurrence to alert."""
        dismissed = await self._async_dismiss_notification(notification_id)
        if dismissed:
            self._plan_fallback_notification_signatures.pop(notification_id, None)
        return dismissed

    async def _async_create_notification(self, *, title: str, message: str, notification_id: str) -> bool:
        """Create a persistent notification if the service is available."""
        if self.hass is None:
            return False
        if defer_persistent_notification(
            self.hass,
            notification_id,
            lambda: self._async_create_deferred_notification(
                title=title,
                message=message,
                notification_id=notification_id,
            ),
            owner_id=self.entry_id,
        ):
            return False
        services = self.hass.services
        has_service = getattr(services, "has_service", None)
        if callable(has_service) and not has_service("persistent_notification", "create"):
            return False
        try:
            await services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": title,
                    "message": message,
                    "notification_id": notification_id,
                },
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - notifications are best-effort Home Assistant I/O.
            return False
        return True

    async def _async_create_deferred_notification(
        self,
        *,
        title: str,
        message: str,
        notification_id: str,
    ) -> None:
        """Create a queued notification and record its signature on success."""
        if notification_id == self._restore_notification_id():
            # Recheck current failures under the same lock as plan refreshes.
            await self.async_resolve_restore_notifications()
            return
        created = await self._async_create_notification(
            title=title,
            message=message,
            notification_id=notification_id,
        )
        if created:
            self._plan_fallback_notification_signatures[notification_id] = (title, message)

    async def _async_dismiss_notifications(self, notification_ids: tuple[str, ...]) -> None:
        """Dismiss persistent notifications if the service is available."""
        for notification_id in notification_ids:
            await self._async_dismiss_plan_fallback_notification(notification_id)

    async def _async_dismiss_notification(self, notification_id: str) -> bool:
        """Dismiss a persistent notification if the service is available."""
        if self.hass is None:
            return False
        cancel_deferred_persistent_notification(self.hass, notification_id)
        services = self.hass.services
        has_service = getattr(services, "has_service", None)
        if callable(has_service) and not has_service("persistent_notification", "dismiss"):
            return False
        try:
            await services.async_call(
                "persistent_notification",
                "dismiss",
                {"notification_id": notification_id},
                blocking=True,
            )
        except Exception:  # noqa: BLE001 - keep failed cleanup retryable without failing device control.
            return False
        return True

    def _ev_handover_kw(self, action: ControlAction) -> float:
        """Cover the live cap until Manual has been confirmed and the new limit can be applied."""
        if (
            _ev_action_wants_power(action)
            and action.desired_state.get("power_limit")
            and self.hass is not None
            and (entities := metered_entities(self.hass, self.entry_data))
        ):
            # The slider may retain 18 A while a new session defaults to 32 A.
            # The planning maximum is not an upper bound on that physical draw.
            number = available_state(self.hass, entities["ev_power_limit_entity"])
            cap = power_capability(number, self.options)
            maximum = finite(number.attributes.get("max")) if number else None
            if cap is None or cap.unit != "A" or maximum is None or maximum < cap.current:
                return float("inf")
            desired = action.desired_state
            limit = desired["power_limit"]
            if (
                desired.get("charging_observed")
                and not desired.get("enphase_restart")
                and desired.get("observed_amps") == cap.current == limit.get("value")
                and limit.get("entity_id") == cap.entity_id
                and limit.get("unit") == "A"
                and (running := self._confirmed_running_kw(entities, cap.current, dt_util.utcnow()))
                and running == limit.get("physical_power_kw")
            ):
                return running
            return maximum * cap.kw_per_unit
        if (
            action.desired_state.get("vehicle_mode") in {GREEN, NOW}
            and _ev_action_wants_power(action)
            and manual_handover_required(self.hass, self.entry_data)
        ):
            return self._live_ev_grid_limit_kw() or float("inf")
        return 0.0

    def _reserve_ev_grid_capacity(
        self,
        action: ControlAction,
        context: DecisionContext | None,
        now: datetime,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Atomically reserve household grid headroom for one EV planner entry."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id:
            return None, None
        self._discard_stale_ev_grid_reservations(reservations)
        if self._external_ev_topology_changed(reservations.get(self.entry_id), action):
            return "ev_external_reservation_topology_changed" if _ev_action_wants_power(action) else None, None
        if _ev_action_wants_power(action) and reservations.get(self.entry_id, {}).get("pending_power_limit"):
            self.sync_ev_grid_reservation()
        previous_feedback = reservations.get(self.entry_id, {})
        result = reserve_ev_grid_capacity(
            reservations,
            self.entry_id,
            action,
            context,
            now,
            self.options,
            handover_kw=self._ev_handover_kw(action),
        )
        if result[0] is None and _ev_action_wants_power(action):
            # Planning can replace executor inputs during an acquisition.
            # Read feedback and any restored cap on the original charger.
            entry_data = dict(self.entry_data)
            self._provisional_ev_capacity = _ProvisionalEVCapacity(
                entry_data,
                self._ev_capacity_inputs(entry_data),
                _positive_float(previous_feedback.get("load_kw")),
            )
            reservation = reservations[self.entry_id]
            for key in (
                "pending_power_limit",
                "confirmed_power_at",
                "confirmed_cap_kw",
                "observed_load_at",
                "observed_load_kw",
                "observed_report_kw",
                "observed_activity_at",
                "cap_reduction",
                EV_RETIRED_CAP_KW,
            ):
                if value := previous_feedback.get(key):
                    reservation[key] = value
            requested_cap = action.desired_state.get("power_limit")
            if (
                previous_feedback.get("confirmed_power_limit") is True
                and isinstance(requested_cap, dict)
                and requested_cap.get("entity_id") == entry_data.get("ev_power_limit_entity")
                and finite(requested_cap.get("physical_power_kw"))
                == reservation["load_kw"]
                == previous_feedback.get("load_kw")
            ):
                reservation["confirmed_power_limit"] = True
        return result

    def _ev_start_headroom_available(self, action: ControlAction, context: DecisionContext | None) -> bool:
        """Require a current reservation covering the requested load and shared headroom."""
        if context is not None and (
            AI_END in action.desired_state
            or action.desired_state.get("vehicle_mode")
            in {
                GREEN,
                NOW,
            }
        ):
            now = dt_util.utcnow()
            context = self._dispatch_context_at(context, now)
            if context is None or not context.slots or (slot := self.live_load_slot(context)) is None:
                return False
            context = replace(context, slots=[slot])
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id or context is None or not context.slots:
            return False
        reservation = reservations.get(self.entry_id)
        if reservation is None:
            return False
        reserved_load = _positive_float(reservation.get("load_kw"))
        # Confirmation of an earlier, lower cap can reduce the provisional
        # reservation while this start waits for persistence or readback.
        needed = max(ev_requested_load_kw(action, self.options), self._ev_handover_kw(action))
        return (
            reserved_load >= needed
            and ev_grid_headroom_reason(
                reservations,
                self.entry_id,
                context,
                reserved_load,
                _positive_float(self.options.get(CONF_GRID_IMPORT_LIMIT_KW)),
                green_other_kw=action.desired_state.get("green_other_kw"),
            )
            is None
        )

    def ai_grid_capacity(self) -> tuple[float, float, float]:
        """Capture reserved EV loads for planning on the event loop."""
        reservations = self._ev_grid_reservations() or {}
        entry_id = self.entry_id or ""
        own = _positive_float(reservations.get(entry_id, {}).get("load_kw"))
        other, limit = other_ev_capacity(reservations, entry_id, float(self.options[CONF_GRID_IMPORT_LIMIT_KW]))
        return own, other, limit

    def _ai_live_safety_rejection(self, action: PlanAction) -> str | None:
        """Recheck thresholds that can be crossed by a small sensor change."""
        if AI_END not in action.desired_state or self.hass is None:
            return None
        if battery := self.entry_data.get(CONF_BATTERY_SOC):
            state = available_state(self.hass, battery)
            soc = finite(state.state) if state is not None else None
            if soc is None or soc < float(self.options[CONF_BATTERY_MIN_SOC_PERCENT]):
                return "ai_battery_reserve_unverified"
        if action.asset == ActionAsset.EV and (vehicle := self.entry_data.get(CONF_EV_SOC)):
            state = available_state(self.hass, vehicle)
            soc = finite(state.state) if state is not None else None
            target = finite(action.desired_state.get("target_soc_percent"))
            if live_target := available_state(self.hass, self.entry_data.get(CONF_EV_SMART_CHARGING_TARGET_SOC)):
                live = finite(live_target.state)
                if live is not None and target is not None:
                    target = min(live, target)
            if soc is None or target is None or soc >= target:
                return "ai_ev_target_reached_or_invalid"
        return None

    def ai_continuation_verified(
        self,
        action: PlanAction,
        ownership: dict[str, Any],
        record: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Confirm the same equipment is still in the locally owned state."""
        if self.hass is None:
            return False
        desired = action.desired_state
        if action.asset == ActionAsset.ENPHASE:
            entity = self.entry_data.get(CONF_ENPHASE_PROFILE)
            state = EnphaseProfileAdapter(self.hass, self.entry_data).observed_state(entity)
            return (
                record.get("confirmed") is True
                and entity == record.get("entity_id")
                and _profile_control_service_for_target(self.entry_data, entity) == record.get("service")
                and state is not None
                and state.state == desired.get("profile")
            )
        if action.asset == ActionAsset.EV:
            live = available_state(self.hass, self.entry_data.get(CONF_EV_CHARGING))
            spending = self.store.data.get("ev_telemetry", {})
            premium = timestamp(spending.get("lease_until"))
            # An extension cannot extend the separately budgeted price lease.
            end = timestamp(desired.get(AI_END))
            if power_entity := self.entry_data.get("ev_power_limit_entity"):
                cap = desired.get("power_limit")
                state = available_state(self.hass, power_entity)
                if (
                    not isinstance(cap, dict)
                    or state is None
                    or cap.get("entity_id") != power_entity
                    or state.attributes.get("unit_of_measurement") != cap.get("unit")
                    or finite(state.state) is None
                    or finite(state.state) != finite(cap.get("value"))
                ):
                    return False
            return (
                live is not None
                and ev_charging_state_proves_active(live.state)
                and ownership.get(_EV_COMMAND_ENTITY_OWNERSHIP_KEY)
                == _ev_command_entity_for_action(action, self.entry_data)
                and (premium is None or (end is not None and premium >= end))
            )
        if action.asset == ActionAsset.DAIKIN:
            control = ownership.get("hvac_control", {})
            target = self.entry_data.get(CONF_DAIKIN_CLIMATE)
            state = available_state(self.hass, target)
            return (
                control.get("main_state_committed") is True
                and not control.get("required_evidence_lost")
                and self._owned_hvac_entry_data().get(CONF_DAIKIN_CLIMATE) == target
                and state is not None
                and state.state == desired.get("hvac_mode")
                and hvac_feedback_is_observed(state)
                and temperature_targets_match(
                    state.attributes.get("temperature"),
                    desired.get("target_temperature"),
                )
                and self._ai_zone_settings_match(desired)
                and live_zone_control_rejection(self.hass, self.entry_data, self.options, desired, control, now) is None
            )
        export = ownership.get(EXPORT_ASSET, {})
        evidence = export_limit_evidence(self.hass, self.entry_data, self.options, now)
        observed = evidence["feedback"]
        return bool(
            export.get("baseline")
            and export.get("expected")
            and not export.get("pending")
            and not export.get("restoring")
            and evidence.get("ready")
            and owned_feedback_issue(export, observed, evidence.get("feedback_issue")) is None
            and expected_setting_matches(export, observed)
            and matches_export_tariff(desired, evidence["blocks"])
        )

    def _ai_zone_settings_match(self, desired: dict[str, Any]) -> bool:
        """Check every retained zone actuator and its target against live state."""
        assert self.hass is not None
        zones = desired.get("zone_intent", {})
        for entity, setting in zones.get("power", {}).items():
            state = available_state(self.hass, entity)
            if state is None or not hvac_feedback_is_observed(state):
                return False
            active = state.state in {"on", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"}
            if (setting == "on" and not active) or (setting == "off" and state.state != "off"):
                return False
        return all(
            (state := available_state(self.hass, entity)) is not None
            and hvac_feedback_is_observed(state)
            and temperature_targets_match(state.attributes.get("temperature"), target)
            for entity, target in zones.get("targets", {}).items()
        )

    def _ai_hvac_grid_available(self, context: DecisionContext | None, now: datetime) -> bool:
        """Recheck shared charger commitments immediately before HVAC acquisition."""
        context = self._dispatch_context_at(context, now)
        if context is None or not context.slots or (slot := self.live_load_slot(context)) is None:
            return False
        own, other, limit = self.ai_grid_capacity()
        reserved = replace(slot, projected_ev_load_kw=max(own, slot.projected_ev_load_kw))
        imported, _ = _projected_grid_flows_kw(reserved)
        return imported is not None and imported + other <= limit

    def _dispatch_import_price(self, context: DecisionContext | None, at: datetime) -> float | None:
        """Missing tariff coverage never grants charging authority."""
        live = self._dispatch_context_at(context, at)
        return live.slots[0].import_price if live is not None and live.slots else None

    def _dispatch_context_at(self, context: DecisionContext | None, at: datetime) -> DecisionContext | None:
        """Start dispatch evidence at the half-open interval covering the actual clock."""
        if context is None:
            return None
        minutes = int(self.options.get(CONF_PLANNING_INTERVAL_MINUTES, 5))
        slots = slots_from(context.slots, at, minutes)
        return context if slots is context.slots else replace(context, slots=slots)

    def live_load_slot(self, context: DecisionContext) -> DecisionSlot | None:
        """Retain forecast margins and add any increase in measured household draw."""
        slot = context.slots[0]
        entity = self.entry_data.get(CONF_HOUSEHOLD_LOAD)
        if not entity:
            return slot
        if self.hass is None or (state := available_state(self.hass, entity)) is None:
            return None
        unit = state.attributes.get("unit_of_measurement") or state.attributes.get("unit")
        current = normalize_power_kw(state.state, str(unit or ""))
        captured = finite(context.ev_evidence.get("ai_load_at_capture_kw"))
        if current is None or captured is None or slot.baseline_load_forecast_kw is None:
            return None
        now = dt_util.utcnow()
        gross_at = load_sample_timestamp(state)
        if gross_at is None or gross_at > now or stale_load_source_since(state, now, self.options) is not None:
            return None
        hvac = (
            0.0
            if context.climate_inputs.get("power_source_type") == "estimated"
            else self._ai_already_metered_power(self.entry_data.get(CONF_DAIKIN_POWER), gross_at, now)
        )
        ev = self._ai_already_metered_power(self.entry_data.get("ev_power_entity"), gross_at, now)
        # Contradictory meters cannot establish that either planned load
        # is already included in the measured household consumption.
        if ev + hvac > current:
            ev = hvac = 0.0
        metered_ev = min(ev, slot.projected_ev_load_kw)
        live_base = current - min(hvac, slot.projected_hvac_load_kw) - metered_ev
        # The projected EV load already covers this part of a rise in gross draw.
        # Missing or asynchronous evidence at either end earns no deduction.
        prior_ev = finite(context.ev_evidence.get("ai_ev_at_capture_kw"))
        ev_rise = max(metered_ev - prior_ev, 0) if prior_ev is not None and 0 <= prior_ev <= captured else 0
        upper = max(slot.baseline_load_forecast_upper_kw or 0, slot.baseline_load_forecast_kw)
        pv_lower = slot.pv_forecast_lower_kw
        if pv_entity := self.entry_data.get(CONF_PV_OBSERVED):
            pv = measured(self.hass.states.get(pv_entity), now, "power") or 0
            pv_lower = min(pv, slot.pv_forecast_kw or 0, pv_lower if pv_lower is not None else pv)
        return replace(
            slot,
            baseline_load_forecast_upper_kw=max(upper + max(current - captured - ev_rise, 0), live_base),
            pv_forecast_lower_kw=pv_lower,
        )

    def _ai_already_metered_power(self, entity: str | None, gross_at: datetime, now: datetime) -> float:
        """Deduct only equipment measurements sampled with the household load."""
        if self.hass is None or not entity:
            return 0.0
        return synchronized_power(self.hass.states.get(entity), gross_at, now) or 0.0

    def _confirmed_ev_stop_limits(self, stopped_at: datetime) -> dict[str, Any] | None:
        limits = dict(self.store.data.get("command_rate_limits", {}))
        if _EV_SAFETY_STOP_FAILED_AT_KEY in limits or _ev_safety_stop_backoff_active(
            self.store.data.get("execution_audit"),
            stopped_at,
            limits=limits,
        ):
            # A proven safe stop closes the failed command episode. Retain an
            # acknowledgement so historical audit failures cannot revive it.
            limits.pop(_EV_SAFETY_STOP_FAILED_AT_KEY, None)
            limits[_EV_SAFE_STOP_CONFIRMED_AT_KEY] = stopped_at
            return limits
        return None

    def _settled_ev_exposure(self, stopped_at: datetime) -> dict[str, Any] | None:
        telemetry = self.store.data.get("ev_telemetry", {})
        if telemetry.get("command_exposure"):
            telemetry = settle_spending(telemetry, stopped_at)
            telemetry.pop("command_exposure", None)
            # The preceding sample is no longer an unmetered billing exposure.
            # Keep the physical reservation independent for unresolved recovery.
            if isinstance(last_sample := telemetry.get("last_sample"), dict):
                telemetry["last_sample"] = {**last_sample, "reserved_kw": 0}
            return telemetry
        return None

    async def _async_end_ev_exposure(self, *, safe_stop_confirmed: bool = False) -> None:
        self._session_limit = None
        self._clear_meter_start()
        if safe_stop_confirmed and (limits := self._confirmed_ev_stop_limits(dt_util.utcnow())) is not None:
            await self.store.async_save_command_rate_limits(limits)
        if callable(self.ev_allocation_deadline_callback):
            self.ev_allocation_deadline_callback(None)
        if (telemetry := self._settled_ev_exposure(dt_util.utcnow())) is not None:
            await self.store.async_save_ev_telemetry(telemetry)

    def _reconcile_ev_grid_reservation(
        self,
        action: ControlAction,
        result: EVCommandResult,
        previous_reservation: dict[str, Any] | None,
    ) -> None:
        """Reconcile a provisional reservation with the command outcome."""
        provisional = self._provisional_ev_capacity
        self._provisional_ev_capacity = None
        wants_power = _ev_action_wants_power(action)
        rollback_succeeded = getattr(result, "rollback_succeeded", None) is True
        command_sent = bool(getattr(result, "command_sent", False))
        post_state = getattr(result, "post_state", {})
        confirmed_power = _positive_float(post_state.get("confirmed_power_kw"))
        pending = post_state.get("pending_power_limit")
        reservations = self._ev_grid_reservations()
        if (
            reservations is not None
            and self.entry_id
            and self._external_ev_topology_changed(
                reservations.get(self.entry_id),
                action,
            )
        ):
            return
        if (
            wants_power
            and result.applied
            and isinstance(pending, dict)
            and reservations is not None
            and self.entry_id in reservations
        ):
            reservation = reservations[self.entry_id]
            now = dt_util.utcnow()
            check_ev_cap_feedback_clock(reservation, now)
            retained_pending = reservation.get("pending_power_limit")
            same_pending_limit = isinstance(retained_pending, dict) and all(
                retained_pending.get(key) == pending.get(key)
                for key in ("entity_id", "value", "unit", "physical_power_kw")
            )
            confirmed_cap = finite(reservation.get("confirmed_cap_kw"))
            retired_cap = finite(reservation.get(EV_RETIRED_CAP_KW))
            requested_cap = finite(pending.get("physical_power_kw"))
            same_confirmed_limit = (requested_cap is not None and requested_cap in (confirmed_cap, retired_cap)) or (
                confirmed_cap is None and timestamp(reservation.get("confirmed_power_at")) is not None
            )
            if getattr(result, "power_limit_written", False) or (not same_pending_limit and not same_confirmed_limit):
                reservation["pending_power_limit"] = pending
                if check_ev_cap_feedback_clock(reservation, now)[1]:
                    confirmed_power = 0
            elif not same_pending_limit:
                # Reading the same setting without a write cannot renew an
                # already consumed cap or retire a subsequent physical peak.
                confirmed_power = 0
        if wants_power and result.applied and confirmed_power > 0:
            if reservations is not None and self.entry_id and self.entry_id in reservations:
                reservation = reservations[self.entry_id]
                now = dt_util.utcnow()
                check_ev_cap_feedback_clock(reservation, now)
                confirmed_at = timestamp(post_state.get("confirmed_power_at")) or now
                if confirmed_at > now:
                    invalidate_ev_cap_feedback_clock(reservation)
                    reservation[EV_RETIRED_CAP_KW] = confirmed_power
                    return
                if not _ev_cap_report_is_current(reservation, confirmed_power, confirmed_at):
                    return
                _record_ev_cap_confirmation(reservation, confirmed_power, confirmed_at)
        if wants_power and not result.applied:
            if rollback_succeeded:
                self._release_ev_grid_reservation()
            elif not command_sent:
                if previous_reservation is None:
                    self._release_ev_grid_reservation()
                else:
                    self._restore_ev_grid_reservation(previous_reservation, provisional=provisional)
            else:
                self._retain_ev_grid_reservation_when_unloaded()
        elif not wants_power:
            if _ev_result_proves_safe(result):
                self._release_ev_grid_reservation()
            elif previous_reservation is not None:
                self._restore_ev_grid_reservation(previous_reservation)
                self._retain_ev_grid_reservation_when_unloaded()

    def _release_ev_grid_reservation(self) -> None:
        """Release this entry's household EV-grid reservation."""
        self._provisional_ev_capacity = None
        if not self.entry_id:
            return
        reservations = self._ev_grid_reservations()
        if reservations is not None:
            reservations.pop(self.entry_id, None)
        self._clear_ev_grid_shedding_claim(self.entry_id)

    def _restore_ev_grid_reservation(
        self,
        reservation: dict[str, Any],
        *,
        cap_rollback_confirmed: bool = False,
        provisional: _ProvisionalEVCapacity | None = None,
    ) -> None:
        """Restore a prior reservation while retaining independent feedback."""
        provisional = provisional or self._provisional_ev_capacity
        reservations = self._ev_grid_reservations()
        if reservations is not None and self.entry_id:
            current = reservations.get(self.entry_id, {})
            pending = reservation.get("pending_power_limit")
            if isinstance(pending, dict) and pending.get(EV_CAP_FEEDBACK_CLOCK_INVALID) is True:
                reservation = dict(reservation)
                invalidate_ev_cap_feedback_clock(reservation)
            elif (
                "confirmed_power_at" in reservation
                and isinstance(proof := reservation.get("cap_reduction"), dict)
                and proof.get(EV_CAP_FEEDBACK_CLOCK_INVALID) is True
            ):
                # The shared proof was retired while its snapshot still held the old timestamp.
                reservation = dict(reservation)
                reservation.pop("confirmed_power_at")
            confirmed_at = timestamp(current.get("confirmed_power_at"))
            previous_confirmation = timestamp(reservation.get("confirmed_power_at"))
            confirmed_load = _positive_float(current.get("load_kw"))
            if (
                not cap_rollback_confirmed
                and confirmed_load > 0
                and confirmed_at is not None
                and (previous_confirmation is None or confirmed_at > previous_confirmation)
            ):
                # An unsent acquisition can still confirm the previous command's reduction.
                reservation = {
                    **reservation,
                    "load_kw": confirmed_load,
                    "observed_load_kw": _positive_float(current.get("observed_load_kw")) or confirmed_load,
                    "confirmed_power_at": confirmed_at.isoformat(),
                }
                _copy_retained_ev_cap_evidence(reservation, current)
            elif (
                current
                and previous_confirmation is not None
                and (confirmed_at is None or confirmed_at < previous_confirmation)
                and isinstance(reduction := reservation.get("cap_reduction"), dict)
            ):
                # A contradictory sample can retract the snapshot's proof while
                # the acquisition is saving. Later reports may have moved on
                # from that sample by the time we restore the snapshot.
                reservation = dict(reservation)
                if provisional is not None and not cap_rollback_confirmed:
                    reservation["load_kw"] = max(
                        _positive_float(reservation.get("load_kw")),
                        provisional.retained_load_kw,
                    )
                    _copy_retained_ev_cap_evidence(reservation, current)
                else:
                    _reopen_ev_cap_reduction(reservation, reduction)
            elif (
                confirmed_at == previous_confirmation
                and current.get("cap_reduction") != reservation.get("cap_reduction")
                and isinstance(proof := current.get("cap_reduction"), dict)
            ):
                # The newest proof can survive while older evidence is disputed.
                reservation = {**reservation, "cap_reduction": _retained_ev_cap_proof(proof)}
            observed_kw = _positive_float(current.get("observed_load_kw"))
            observed_limit_kw = _positive_float(current.get("observed_limit_kw"))
            if cap_rollback_confirmed and (live_limit_kw := self._live_ev_grid_limit_kw()) is not None:
                # Power feedback may have sampled the rejected start's own cap.
                observed_limit_kw = live_limit_kw
            feedback_kw = max(observed_kw, observed_limit_kw)
            if feedback_kw > _positive_float(reservation.get("load_kw")):
                # A rejected start may have observed a higher manual limit or
                # physical draw during preparation. Keep that feedback while
                # releasing the capacity requested only by the rejected start.
                reservation = {**reservation, "load_kw": feedback_kw}
                if observed_kw > _positive_float(reservation.get("observed_load_kw")):
                    reservation["observed_load_kw"] = observed_kw
                if observed_limit_kw > _positive_float(reservation.get("observed_limit_kw")):
                    reservation["observed_limit_kw"] = observed_limit_kw
                reservation.pop("confirmed_power_limit", None)
            if (reported := timestamp(current.get("observed_load_at"))) is not None:
                # An equally high sample can still supersede older stop evidence.
                reservation = dict(reservation)
                report_kw = _positive_float(current.get("observed_report_kw")) or observed_kw or confirmed_load
                _retain_ev_cap_readback(reservation, report_kw, reported)
                _note_ev_draw_report(reservation, report_kw, reported)
            if (active_at := timestamp(current.get("observed_activity_at"))) is not None and (
                (previous_active := timestamp(reservation.get("observed_activity_at"))) is None
                or active_at > previous_active
            ):
                reservation["observed_activity_at"] = active_at.isoformat()
            reservations[self.entry_id] = reservation

    def _retain_ev_grid_reservation_when_unloaded(self) -> None:
        """Keep uncertain charger load reserved even if its config entry unloads."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id:
            return
        reservation = reservations.get(self.entry_id)
        if not isinstance(reservation, dict):
            return
        reservation[EV_RESERVATION_RETAIN_WHEN_UNLOADED] = True

    def _ev_capacity_inputs(self, entry_data: dict[str, Any]) -> dict[str, Any]:
        """Capture the original connection source and options for a native limit."""
        options = power_limit_options(self.options) if entry_data.get("ev_power_limit_entity") else {}
        return {CONF_EV_CONNECTED: entry_data.get(CONF_EV_CONNECTED), **options}

    def _live_ev_grid_limit_kw(self) -> float | None:
        """Read the current physical cap using the acquisition's original settings."""
        assert self.hass is not None
        provisional = self._provisional_ev_capacity
        entry_data, options = (
            (provisional.entry_data, provisional.options)
            if provisional
            else (
                self.entry_data,
                self.options,
            )
        )
        limit_id = entry_data.get("ev_power_limit_entity")
        state = self.hass.states.get(limit_id) if limit_id else None
        limit = power_capability(state, options)
        return limit.current * limit.kw_per_unit if limit is not None else None

    def _retain_external_ev_grid_reservation(
        self,
        entry_data: dict[str, Any] | None = None,
        *,
        capacity_inputs: dict[str, Any] | None = None,
    ) -> None:
        """Keep restored active baseline load without planner stop ownership."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id:
            return
        reservation = reservations.get(self.entry_id)
        if not isinstance(reservation, dict):
            return
        if reservation.get(EV_RESERVATION_EXTERNAL_BASELINE) is not True:
            current_topology = _ev_control_topology(self.entry_data)
            topology = current_topology if entry_data is None else _ev_control_topology(entry_data)
            if capacity_inputs is None and topology == current_topology:
                capacity_inputs = self._ev_capacity_inputs(self.entry_data)
            if isinstance(capacity_inputs, dict):
                connected_id = capacity_inputs.get(CONF_EV_CONNECTED)
                if isinstance(connected_id, str) and connected_id:
                    topology[CONF_EV_CONNECTED] = connected_id
                if topology.get("ev_power_limit_entity"):
                    reservation[EV_RESERVATION_EXTERNAL_POWER_OPTIONS] = power_limit_options(capacity_inputs)
            reservation[EV_RESERVATION_EXTERNAL_TOPOLOGY] = topology
        reservation[EV_RESERVATION_EXTERNAL_BASELINE] = True
        reservation[EV_RESERVATION_RETAIN_WHEN_UNLOADED] = True

    def _external_ev_topology_changed(self, reservation: Any, action: ControlAction) -> bool:
        """Keep commands on replacement controls from spending or clearing original load."""
        topology = _external_ev_topology(reservation)
        if topology is None:
            return False
        current = self._ev_entry_data_for_action(action)
        return (
            _ev_stop_inputs(topology) != _ev_stop_inputs(current)
            or _ev_command_entity_for_action(action, topology) != _ev_command_entity_for_action(action, current)
            or topology.get("ev_power_limit_entity") != current.get("ev_power_limit_entity")
        )

    def external_ev_watch_inputs(self) -> tuple[str | None, str | None, str | None, str | None, str | None]:
        """Watch the saved charger inputs after the external reservation is persisted."""
        topology = _external_ev_topology(self.store.data.get("ev_grid_reservation")) or {}
        return (*_ev_stop_inputs(topology), topology.get("ev_power_limit_entity"), topology.get(CONF_EV_CONNECTED))

    def _retain_observed_ev_load_after_rollback(self, *, command_sent: bool) -> bool:
        """Keep independent charger load when a first start is rolled back."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id:
            return False
        current = reservations.get(self.entry_id)
        if not isinstance(current, dict):
            return False
        assert self.hass is not None
        self.sync_ev_grid_reservation()
        provisional = self._provisional_ev_capacity
        entry_data, capacity_inputs = (
            (provisional.entry_data, provisional.options)
            if provisional
            else (
                self.entry_data,
                self._ev_capacity_inputs(self.entry_data),
            )
        )
        observed_load_kw = _positive_float(current.get("observed_load_kw"))
        observed_limit_kw = _positive_float(current.get("observed_limit_kw"))
        if command_sent:
            # A power callback may have sampled the rejected start's own
            # setpoint. After compensation use the live, restored limit.
            observed_limit_kw = self._live_ev_grid_limit_kw() or 0
        if observed_limit_kw and not _external_ev_limit_supported(self.hass, entry_data, observed_load_kw):
            observed_limit_kw = 0
        retained_kw = max(observed_load_kw, observed_limit_kw)
        if not retained_kw:
            return False
        reservations[self.entry_id] = {
            "load_kw": retained_kw,
            "limit_kw": current["limit_kw"],
            "reserved_at": current["reserved_at"],
            "observed_load_kw": observed_load_kw,
            "observed_limit_kw": observed_limit_kw,
        }
        reservations[self.entry_id].update(
            {
                key: current[key]
                for key in ("observed_load_at", "observed_report_kw", "observed_activity_at")
                if key in current
            }
        )
        self._retain_external_ev_grid_reservation(entry_data, capacity_inputs=capacity_inputs)
        self._provisional_ev_capacity = None
        return True

    def external_ev_grid_stop_confirmed(self) -> bool:
        """Check live, independent feedback before releasing external capacity."""
        if self.hass is None or not self.entry_id:
            return False
        reservations = self._ev_grid_reservations()
        reservation = reservations.get(self.entry_id) if reservations is not None else None
        topology = _external_ev_topology(reservation)
        if topology is None:
            return False
        assert reservation is not None
        now = dt_util.utcnow()
        reserved_at = timestamp(reservation.get("reserved_at"))
        if reserved_at is None:
            return False
        latest_stop_feedback = None
        control_id, charging_id, power_id = _ev_stop_inputs(topology)
        activity_at = timestamp(reservation.get("observed_activity_at"))
        boundary = max(reserved_at, activity_at or reserved_at)
        if control_id:
            control, control_at = self._external_ev_stop_source(control_id, now)
            if control_at is None or connection(getattr(control, "state", None)) is not False:
                return False
            latest_stop_feedback = control_at
        if charging_id:
            charging, charging_at = self._external_ev_stop_source(charging_id, now)
            if charging_at is None or not ev_charging_state_proves_safe(getattr(charging, "state", None)):
                return False
            latest_stop_feedback = max(latest_stop_feedback or charging_at, charging_at)
        if latest_stop_feedback is None:
            return False
        if power_id:
            power_state = self.hass.states.get(power_id)
            clock = self._ev_meter_clock(power_state)
            power_at = current_sample_reported_at(power_state, now, signal_clock=clock)
            observed_at = timestamp(reservation.get("observed_load_at")) or reserved_at
            return (
                power_at is not None
                and power_at > max(boundary, observed_at)
                and measured(power_state, now, "power") == 0
            )
        return latest_stop_feedback > boundary

    def _external_ev_stop_source(self, entity_id: str, now: datetime) -> tuple[State | None, datetime | None]:
        assert self.hass is not None
        state = self.hass.states.get(entity_id)
        at = current_sample_reported_at(state, now, signal_clock=self._native_ev_signal_clocks.get(entity_id))
        if at is None and state is not None and "sampled_at_utc" in state.attributes:
            self.note_external_ev_signal_clock(entity_id, state, None)
        return state, at

    def release_stopped_external_ev_grid_capacity(self) -> bool:
        """Retire external load accounting without obtaining charger ownership."""
        if not self.external_ev_grid_stop_confirmed():
            return False
        self._release_ev_grid_reservation()
        return True

    def note_ev_grid_power_report(
        self,
        power_state: State,
        *,
        on_evidence_changed: Callable[[], None] | None = None,
        received_at: datetime | None = None,
    ) -> bool:
        """Retain newly usable draw and keep later stop evidence ordered."""
        now = dt_util.utcnow()
        clock = self._ev_meter_clock(power_state, received_at)
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "")
        if not isinstance(reservation, dict):
            return self.sync_ev_grid_reservation(
                power_state=power_state,
                received_at=received_at,
                on_evidence_changed=on_evidence_changed,
            )
        external_topology = _external_ev_topology(reservation)
        topology = external_topology
        if topology is None and self._provisional_ev_capacity is not None:
            topology = self._provisional_ev_capacity.entry_data
        if topology is None:
            topology = self.store.data.get("ownership", {}).get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
        if isinstance(topology, dict) and power_state.entity_id != topology.get("ev_power_entity"):
            return False
        confirmed_at, clock_changed = check_ev_cap_feedback_clock(reservation, now)
        if clock_changed:
            increased = self.sync_ev_grid_reservation(
                power_state=power_state,
                received_at=received_at,
                on_evidence_changed=on_evidence_changed,
            )
            if not increased:
                if on_evidence_changed is None:
                    self._notify_ev_draw_changed(reservation)
                else:
                    on_evidence_changed()
            return increased
        observed = measured(power_state, now, "power")
        reported = current_sample_reported_at(power_state, now, received_at=received_at, signal_clock=clock)
        if reported is None:
            fallback = unverified_positive_power(power_state, now, received_at)
            if fallback is None:
                return False
            draw, receipt = fallback
            increased = _raise_ev_draw_reservation(reservation, draw)
            if _note_ev_activity(reservation, receipt) and not increased:
                self._notify_ev_draw_changed(reservation)
            return increased
        new_external_meter_activity = False
        if observed and external_topology and external_topology.get("ev_power_limit_entity"):
            previous_draw = timestamp(reservation.get("observed_load_at"))
            # An unchanged report can make an old positive meter usable without a state-change event.
            new_external_meter_activity = previous_draw is None or (now - previous_draw).total_seconds() > 600
        reduction = reservation.get("cap_reduction")
        if (
            "pending_power_limit" in reservation
            or new_external_meter_activity
            or (observed is not None and observed > _positive_float(reservation.get("load_kw")))
            or (
                isinstance(reduction, dict)
                and observed is not None
                and reported is not None
                and (
                    _ev_cap_readback_changes_proof(reduction, observed, reported)
                    or any(
                        _ev_cap_readback_changes_proof(proof, observed, reported)
                        for proof in reduction.get("history", ())
                    )
                )
            )
        ):
            return self.sync_ev_grid_reservation(
                power_state=power_state,
                received_at=received_at,
                on_evidence_changed=on_evidence_changed,
            )
        if (
            observed is not None
            and observed > 0
            and reported is not None
            and (confirmed_at is None or reported >= confirmed_at)
        ):
            reservation["observed_load_kw"] = max(_positive_float(reservation.get("observed_load_kw")), observed)
            if _note_ev_draw_report(reservation, observed, reported):
                self._notify_ev_draw_changed(reservation)
        return False

    def sync_ev_grid_reservation(
        self,
        *,
        power_state: Any = None,
        limit_state: State | None = None,
        received_at: datetime | None = None,
        on_evidence_changed: Callable[[], None] | None = None,
    ) -> bool:
        """Refresh capacity and report whether its retained load increased."""
        reservations = self._ev_grid_reservations()
        if reservations is None or not self.entry_id:
            return False
        reservation = reservations.get(self.entry_id)
        ownership = self.store.data.get("ownership", {})
        if reservation is None and "ev_power_limit_entity" not in ownership.get("ev_smart_charging_state", {}):
            return False
        topology = _external_ev_topology(reservation)
        # Missing original settings leave measured draw authoritative for an
        # external mapping. Legacy reservations without a mapping use live settings.
        provisional = self._provisional_ev_capacity
        entry_data, power_options = (
            (provisional.entry_data, provisional.options)
            if provisional
            else (
                self.entry_data,
                self.options,
            )
        )
        fixed_source = provisional is not None
        if topology is not None:
            assert reservation is not None
            entry_data, power_options = topology, reservation.get(EV_RESERVATION_EXTERNAL_POWER_OPTIONS, {})
            fixed_source = True
        elif provisional is None:
            saved_topology = ownership.get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
            if isinstance(saved_topology, dict):
                entry_data = saved_topology
                power_options = ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, self.options)
                fixed_source = True
        power_id = entry_data.get("ev_power_entity")
        if power_state is None or ((fixed_source or reservation is None) and power_state.entity_id != power_id):
            power_state = self.hass.states.get(power_id) if self.hass and power_id else None
            received_at = None
        now = dt_util.utcnow()
        clock = self._ev_meter_clock(power_state, received_at)
        reported = current_sample_reported_at(power_state, now, received_at=received_at, signal_clock=clock)
        fallback = None
        if reported is None:
            # A suspicious sample can increase reserved capacity without proving a reduction or stop.
            fallback = unverified_positive_power(power_state, now, received_at)
            observed = fallback[0] if fallback is not None else None
        else:
            observed = measured(power_state, now, "power")
        if not isinstance(reservation, dict):
            # A confirmed stop can retire capacity while the native cap is still owned.
            draw_at = fallback[1] if fallback is not None else reported
            if not observed or draw_at is None:
                return False
            reservation = reservations[self.entry_id] = {
                "load_kw": 0.0,
                "reserved_at": draw_at.isoformat(),
                EV_RESERVATION_RETAIN_WHEN_UNLOADED: True,
            }
        previous_load_kw = _positive_float(reservation.get("load_kw"))
        activity_changed = fallback is not None and _note_ev_activity(reservation, fallback[1])
        limit_id = entry_data.get("ev_power_limit_entity")
        current_limit = self.hass.states.get(limit_id) if self.hass and limit_id else None
        capability = power_capability(current_limit, power_options)
        confirmed_at, clock_changed = check_ev_cap_feedback_clock(reservation, now)
        proof_changed = _retain_ev_cap_readback(reservation, observed, reported, provisional)
        if confirmed_at is not None and reported is not None and reported < confirmed_at:
            # A queued event must retain physical peaks, but cannot undo a
            # reduction proven by a newer sample. Keep this boundary after a
            # subsequent increase so older events cannot revive retired peaks.
            observed = None
        pending = reservation.get("pending_power_limit", {})
        command_at = timestamp(pending.get("at")) if isinstance(pending, dict) else None
        session = metered_entities(self.hass, entry_data) if command_at else {}
        confirmed_limit = (
            capability is not None
            and command_at is not None
            and reported is not None
            and reported >= command_at
            and _ev_cap_report_is_current(reservation, capability.current * capability.kw_per_unit, reported)
            and pending.get("version") == 1
            and pending.get("entity_id") == limit_id
            and pending.get("unit") == capability.unit
            and finite(pending.get("value")) == capability.current
            and finite(pending.get("physical_power_kw")) == capability.current * capability.kw_per_unit
            and observed is not None
            and observed <= capability.current * capability.kw_per_unit + 0.01
            and (not session or observed > 0 and session_amps(self.hass, session) == capability.current)
        )
        draw_changed = _note_ev_draw_report(reservation, observed, reported)
        if confirmed_limit:
            assert capability is not None and reported is not None
            confirmed_at = reported
            _record_ev_cap_confirmation(reservation, capability.current * capability.kw_per_unit, reported, provisional)
        observed_limit_kw = capability.current * capability.kw_per_unit if capability is not None else 0
        if (
            limit_state is not None
            and limit_state is not current_limit
            and (not fixed_source or limit_state.entity_id == limit_id)
        ):
            # A queued higher setpoint remains load evidence even when its
            # successor is unavailable. Use only the live state to prove a reduction.
            limit_reported = reported_at(limit_state)
            if (
                limit_reported is not None
                and (confirmed_at is None or limit_reported >= confirmed_at)
                and (event_capability := power_capability(limit_state, power_options)) is not None
            ):
                observed_limit_kw = max(observed_limit_kw, event_capability.current * event_capability.kw_per_unit)
        if (
            topology is not None
            and observed_limit_kw
            and not _external_ev_limit_supported(self.hass, topology, observed or 0)
        ):
            observed_limit_kw = 0
        still_confirmed = bool(
            reservation.get("confirmed_power_limit")
            and capability is not None
            and observed_limit_kw <= _positive_float(reservation.get("load_kw"))
            and (observed is None or observed <= _positive_float(reservation.get("load_kw")) + 0.01)
        )
        if not still_confirmed:
            # Fresh physical draw can exceed a configured rate or a previously
            # confirmed limit. Preserve that higher load until a confirmed
            # reduction or stop, including when later telemetry is unavailable.
            reservation.pop("confirmed_power_limit", None)
            if observed is not None:
                reservation["observed_load_kw"] = max(
                    _positive_float(reservation.get("observed_load_kw")),
                    observed,
                )
            if observed_limit_kw > _positive_float(reservation.get("observed_limit_kw")):
                reservation["observed_limit_kw"] = observed_limit_kw
            reservation["load_kw"] = max(
                _positive_float(reservation.get("load_kw")),
                _positive_float(self.options.get(CONF_EV_CHARGE_RATE_KW)) if topology is None else 0,
                observed_limit_kw,
                observed or 0,
            )
        reservation["limit_kw"] = _positive_float(self.options.get(CONF_GRID_IMPORT_LIMIT_KW))
        increased = _positive_float(reservation.get("load_kw")) > previous_load_kw
        if (confirmed_limit or proof_changed or (clock_changed and not increased)) and on_evidence_changed is not None:
            on_evidence_changed()
        elif not increased and (activity_changed or clock_changed or draw_changed):
            self._notify_ev_draw_changed(reservation)
        return increased

    def _notify_ev_draw_changed(self, reservation: dict[str, Any]) -> None:
        if self.ev_grid_draw_observed is None:
            return
        saved = self.store.data.get("ownership", {}).get("ev_smart_charging_state", {})
        if (isinstance(saved, dict) and "ev_power_limit_entity" in saved) or reservation.get(
            EV_RESERVATION_EXTERNAL_BASELINE
        ) is True:
            self.ev_grid_draw_observed()

    async def async_persist_ev_grid_reservation(self) -> None:
        """Persist this entry's current reservation high-watermark."""
        reservation: dict[str, Any] = {}
        reservations = self._ev_grid_reservations()
        current = None
        if reservations is not None and self.entry_id:
            current = reservations.get(self.entry_id)
            if isinstance(current, dict):
                reservation = {**dict(current), "active": True}
        pending_handoff = reservation.pop(EV_RESERVATION_HANDOFF_PENDING, False)
        if not reservation:
            reservation = {"active": False}
        save_reservation = getattr(self.store, "async_save_ev_grid_reservation", None)
        if callable(save_reservation):
            await save_reservation(reservation)
        else:
            self.store.data["ev_grid_reservation"] = reservation
        if pending_handoff and current is not None:
            current.pop(EV_RESERVATION_HANDOFF_PENDING, None)
        if self.ev_grid_reservation_persisted is not None:
            self.ev_grid_reservation_persisted()

    def retain_ev_grid_handoff(self) -> None:
        """Keep feedback the replacement runtime must persist before planning."""
        self._retain_ev_grid_reservation_when_unloaded()
        reservations = self._ev_grid_reservations() or {}
        if (reservation := reservations.get(self.entry_id or "")) is not None:
            reservation[EV_RESERVATION_HANDOFF_PENDING] = True

    def _ev_grid_reservations(self) -> dict[str, dict[str, Any]] | None:
        """Return the in-memory reservation map shared by loaded planner entries."""
        domain_data = self._ev_grid_domain_data()
        if domain_data is None:
            return None
        reservations = domain_data.setdefault("ev_grid_reservations", {})
        return reservations if isinstance(reservations, dict) else None

    def _owned_ev_control_topology(self) -> dict[str, Any] | None:
        """Return the actuator topology that created pending EV ownership."""
        ownership = self.store.data.get("ownership")
        if not isinstance(ownership, dict):
            return None
        topology = ownership.get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY)
        return dict(topology) if isinstance(topology, dict) else None

    def _has_ev_grid_reservation(self) -> bool:
        """Return whether this entry has planner-controlled EV grid capacity."""
        reservations = self._ev_grid_reservations()
        reservation = reservations.get(self.entry_id) if self.entry_id and isinstance(reservations, dict) else None
        return _planner_controlled_ev_reservation(reservation)

    def ev_grid_draw_at(self) -> datetime | None:
        """Return the most recent metered draw retained for this reservation."""
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "", {})
        return timestamp(reservation.get("observed_load_at"))

    def ev_grid_activity_at(self) -> datetime | None:
        """Return the reservation's latest metered draw or active control evidence."""
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "", {})
        draw_at = timestamp(reservation.get("observed_load_at"))
        active_at = timestamp(reservation.get("observed_activity_at"))
        if draw_at is None:
            return active_at
        return max(draw_at, active_at or draw_at)

    def native_ev_signal_sources(self) -> tuple[str | None, str | None, str | None]:
        """Return the original stop and activity sources while the native cap is owned."""
        binding = self._native_ev_signal_binding()
        return binding[:3] if binding is not None else (None, None, None)

    def _native_ev_signal_binding(self) -> tuple[str | None, str | None, str | None, str | None, str | None] | None:
        ownership = self.store.data.get("ownership", {})
        if "ev_power_limit_entity" not in ownership.get("ev_smart_charging_state", {}):
            return None
        topology = self._ev_restore_entry_data(ownership)
        control, charging, power = _ev_stop_inputs(topology)
        return control, charging, topology.get(CONF_EV_CONNECTED), topology.get("ev_power_limit_entity"), power

    def _external_ev_signal_binding(self) -> tuple[str | None, str | None, str | None, str | None, str | None] | None:
        reservations = self._ev_grid_reservations() or {}
        topology = _external_ev_topology(reservations.get(self.entry_id or ""))
        if topology is None:
            return None
        control, charging, power = _ev_stop_inputs(topology)
        return control, charging, topology.get(CONF_EV_CONNECTED), topology.get("ev_power_limit_entity"), power

    def _adopt_native_ev_signal_clocks(self) -> dict[str, EVImplicitSignalClock]:
        """Reuse clocks for unchanged original reports in this Home Assistant process."""
        if not isinstance(self.hass, HomeAssistant) or not self.entry_id:
            return {}
        handoffs = cast(
            dict[str, _EVSignalClockHandoff],
            self.hass.data.get(DOMAIN, {}).get(EV_SIGNAL_CLOCK_HANDOFFS, {}),
        )
        handoff = handoffs.get(self.entry_id)
        if handoff is None:
            return {}
        handoff.close()
        if handoff.binding != (self._native_ev_signal_binding() or self._external_ev_signal_binding()):
            handoffs.pop(self.entry_id)
            return {}
        retained: dict[str, tuple[EVImplicitSignalClock, State | None]] = {}
        for entity_id, (recorded_clock, report) in handoff.signals.items():
            state = self.hass.states.get(entity_id)
            clock: EVImplicitSignalClock | None = recorded_clock
            if state is None or state.last_changed != recorded_clock.last_changed:
                clock = recorded_clock.without_raw_epoch()
            elif state is not report:
                # An unobserved report can keep its raw state while changing clock modes.
                clock = replace(recorded_clock, started_at=None)
            if clock is not None:
                retained[entity_id] = (clock, state)
        handoff.signals = retained
        handoff.clocks.clear()
        handoff.clocks.update({entity_id: clock for entity_id, (clock, _report) in retained.items()})
        if not handoff.signals:
            handoffs.pop(self.entry_id)
        return handoff.clocks

    def retain_ev_signal_clock_handoff(self) -> None:
        """Observe the original native signals until ownership resolves or a replacement attaches."""
        native_binding = self._native_ev_signal_binding()
        if not isinstance(self.hass, HomeAssistant) or not self.entry_id:
            return
        domain_data = self._ev_grid_domain_data()
        if domain_data is None:
            return
        binding = native_binding or self._external_ev_signal_binding()
        if binding is None:
            handoff = domain_data.get(EV_SIGNAL_CLOCK_HANDOFFS, {}).pop(self.entry_id, None)
            if handoff is not None:
                handoff.close()
            return
        reservations = self._ev_grid_reservations()
        if reservations is None:
            return
        handoffs = domain_data.setdefault(EV_SIGNAL_CLOCK_HANDOFFS, {})
        handoff = handoffs.get(self.entry_id)
        if handoff is None or handoff.binding != binding:
            if handoff is not None:
                handoff.close()
            handoff = handoffs[self.entry_id] = _EVSignalClockHandoff(binding, {}, self._native_ev_signal_clocks)
        ownership = self.store.data.get("ownership", {})
        cap_options = ownership.get(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, self.options)
        if native_binding is None:
            cap_options = reservations[self.entry_id].get(EV_RESERVATION_EXTERNAL_POWER_OPTIONS, {})
        handoff.observe(
            self.hass,
            reservations,
            self.entry_id,
            _positive_float(self.options.get(CONF_EV_CHARGE_RATE_KW)),
            _positive_float(self.options.get(CONF_GRID_IMPORT_LIMIT_KW)),
            cap_options if isinstance(cap_options, dict) else self.options,
            native=native_binding is not None,
        )

    def _remember_ev_signal_clock_handoff(self, entity_id: str, state: State | None) -> None:
        domain_data = self._ev_grid_domain_data()
        binding = self._native_ev_signal_binding() or self._external_ev_signal_binding()
        if domain_data is None or not self.entry_id or binding is None or entity_id not in (*binding[:3], binding[4]):
            return
        handoffs = domain_data.setdefault(EV_SIGNAL_CLOCK_HANDOFFS, {})
        handoff = handoffs.get(self.entry_id)
        if handoff is None or handoff.binding != binding:
            if handoff is not None:
                handoff.close()
            handoff = handoffs[self.entry_id] = _EVSignalClockHandoff(binding, {}, self._native_ev_signal_clocks)
        clock = self._native_ev_signal_clocks.get(entity_id)
        if clock is None:
            handoff.signals.pop(entity_id, None)
            if not handoff.signals:
                handoff.close()
                handoffs.pop(self.entry_id, None)
            return
        handoff.signals[entity_id] = (clock, state)

    def note_native_ev_signal_report(self, entity_id: str, state: State | None, previous: State | None) -> bool | None:
        """Retain native signal timing and active evidence during normal listener operation."""
        binding = self._native_ev_signal_binding()
        if binding is None or entity_id not in binding[:3]:
            return None
        now = dt_util.utcnow()
        clock_invalidated = self._ev_feedback_clock_changed(now)
        clock_changed = self._record_native_ev_signal_clock(
            entity_id,
            state,
            previous,
            (*binding[:3], binding[4]),
            received_at=state.last_updated if state is not None else None,
        )
        if state is None:
            return False if clock_invalidated else None
        control, charging = binding[:2]
        previous_activity = (
            None
            if clock_changed or "sampled_at_utc" in state.attributes
            else getattr(
                previous,
                "state",
                None,
            )
        )
        if (
            ev_cap_may_become_active(
                entity_id,
                previous_activity,
                state.state,
                control_ids=(control,),
                charging_id=charging,
            )
            and (at := self.native_ev_signal_reported_at(state, now)) is not None
        ):
            capacity_changed = self._retain_native_ev_activity(at)
            if capacity_changed is not None:
                return capacity_changed
        return False if clock_invalidated else None

    def note_native_ev_signal_heartbeat(self, state: State, received_at: datetime) -> bool:
        """Invalidate stop evidence when an identical report reveals a backward clock."""
        binding = self._native_ev_signal_binding()
        if binding is None or state.entity_id not in binding[:3]:
            return False
        if received_at < state.last_updated:
            self._record_native_ev_signal_clock(
                state.entity_id,
                state,
                state,
                (*binding[:3], binding[4]),
                received_at=received_at,
            )
        return self._ev_feedback_clock_changed(dt_util.utcnow())

    def note_external_ev_signal_clock(
        self,
        entity_id: str,
        state: State | None,
        previous: State | None,
        received_at: datetime | None = None,
    ) -> bool:
        """Keep source timing and report newer activity on the original charger."""
        binding = self._external_ev_signal_binding()
        if binding is None or entity_id not in binding[:3]:
            return False
        now = dt_util.utcnow()
        clock_invalidated = self._ev_feedback_clock_changed(now)
        clock_changed = self._record_native_ev_signal_clock(
            entity_id,
            state,
            previous,
            (*binding[:3], binding[4]),
            received_at=received_at,
        )
        if state is None:
            return clock_invalidated
        previous_activity = (
            None
            if clock_changed or "sampled_at_utc" in state.attributes
            else getattr(
                previous,
                "state",
                None,
            )
        )
        if not ev_cap_may_become_active(
            entity_id,
            previous_activity,
            state.state,
            control_ids=(binding[0],),
            charging_id=binding[1],
        ):
            return clock_invalidated
        at = self.native_ev_signal_reported_at(state, now, received_at=received_at)
        if at is None:
            return clock_invalidated
        reservations = self._ev_grid_reservations() or {}
        return _note_ev_activity(reservations[self.entry_id or ""], at) or clock_invalidated

    def _ev_feedback_clock_changed(self, now: datetime) -> bool:
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "")
        return reservation is not None and check_ev_cap_feedback_clock(reservation, now)[1]

    def _ev_meter_clock(
        self,
        state: State | None,
        received_at: datetime | None = None,
    ) -> EVImplicitSignalClock | None:
        if state is not None and "sampled_at_utc" in state.attributes:
            binding = self._native_ev_signal_binding() or self._external_ev_signal_binding()
            if binding is not None and state.entity_id == binding[4]:
                sources = (*binding[:3], binding[4])
                self._record_native_ev_signal_clock(state.entity_id, state, None, sources, received_at=received_at)
                return self._native_ev_signal_clocks.get(state.entity_id)
        return None

    def native_ev_signal_reported_at(
        self,
        state: State,
        now: datetime,
        *,
        received_at: datetime | None = None,
    ) -> datetime | None:
        """Read an implicit report in the clock mode that was active at its receipt."""
        return stop_signal_reported_at(
            state,
            now,
            received_at=received_at,
            implicit_clock=self._native_ev_signal_clocks.get(state.entity_id),
        )

    def _record_native_ev_signal_clock(
        self,
        entity_id: str,
        state: State | None,
        previous: State | None,
        sources: tuple[str | None, ...],
        *,
        received_at: datetime | None = None,
    ) -> bool:
        clock_changed, clock = updated_ev_signal_clock(
            state,
            previous,
            self._native_ev_signal_clocks.get(entity_id),
            received_at,
        )
        if clock is not None:
            for old_source in self._native_ev_signal_clocks.keys() - set(sources):
                self._native_ev_signal_clocks.pop(old_source)
            self._native_ev_signal_clocks[entity_id] = clock
            self._remember_ev_signal_clock_handoff(entity_id, state)
        elif self._native_ev_signal_clocks.pop(entity_id, None) is not None:
            self._remember_ev_signal_clock_handoff(entity_id, None)
        return clock_changed

    def _retain_native_ev_activity(self, at: datetime) -> bool | None:
        """Preserve newer active control proof, reporting whether it also restored a capacity claim."""
        ownership = self.store.data.get("ownership", {}).get("ev_smart_charging_state", {})
        reservations = self._ev_grid_reservations()
        if "ev_power_limit_entity" not in ownership or reservations is None or not self.entry_id:
            return None
        reservation = reservations.get(self.entry_id)
        new_claim = reservation is None
        if reservation is None:
            reservation = reservations[self.entry_id] = {
                "load_kw": 0.0,
                "reserved_at": at.isoformat(),
                EV_RESERVATION_RETAIN_WHEN_UNLOADED: True,
            }
            self.sync_ev_grid_reservation()
        return new_claim if _note_ev_activity(reservation, at) else None

    def observe_ev_unload(
        self,
        observations: ExitStack,
        on_feedback: Callable[[bool], None],
        *,
        preserve_control: bool,
    ) -> None:
        """Retain applicable EV feedback from listener shutdown through handoff."""
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "")
        ownership = self.store.data.get("ownership", {})
        if reservation is None and not any(key in ownership for key in _EV_OWNERSHIP_KEYS):
            return
        self._retain_ev_grid_reservation_when_unloaded()
        entry_data = _external_ev_topology(reservation) or self._ev_restore_entry_data(ownership)
        retained = self._observe_native_ev_stop(
            observations,
            entry_data,
            on_feedback=on_feedback,
            preserve_control=preserve_control,
        )
        key = (*_ev_stop_inputs(entry_data), entry_data.get(CONF_EV_CONNECTED))
        self._ev_unload_draw = (key, retained)
        observations.callback(setattr, self, "_ev_unload_draw", None)

    def observe_ev_setup(self, observations: ExitStack, on_feedback: Callable[[bool], None]) -> bool:
        """Keep original charger evidence while setup prepares regular listeners."""
        ownership = self.store.data.get("ownership", {})
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "")
        topology = _external_ev_topology(reservation)
        previous_load = _positive_float(reservation.get("load_kw")) if reservation is not None else 0.0
        self._observe_native_ev_stop(
            observations,
            topology if topology is not None else self._ev_restore_entry_data(ownership),
            on_feedback=on_feedback,
            preserve_control=True,
        )
        if self.sync_ev_grid_reservation(on_evidence_changed=partial(on_feedback, False)):
            on_feedback(True)
        current = (self._ev_grid_reservations() or {}).get(self.entry_id or "", {})
        return _positive_float(current.get("load_kw")) > previous_load

    def _observe_native_ev_adapter(
        self,
        observations: ExitStack,
        adapter: EVChargerAdapter,
        entry_data: dict[str, Any],
    ) -> None:
        adapter.stop_observations = self._observe_native_ev_stop(observations, entry_data)
        adapter.retained_draw_at = self.ev_grid_draw_at

    def _observe_native_ev_stop(
        self,
        observations: ExitStack,
        entry_data: dict[str, Any],
        *,
        on_feedback: Callable[[bool], None] | None = None,
        preserve_control: bool = False,
    ) -> NativeEVStopObservations:
        """Retain meter and control evidence through one restore or unload."""
        control_id, charging_id, power_id = _ev_stop_inputs(entry_data)
        connection_id = entry_data.get(CONF_EV_CONNECTED)
        key = (control_id, charging_id, power_id, connection_id)
        if self._ev_unload_draw is not None and self._ev_unload_draw[0] == key:
            return self._ev_unload_draw[1]
        reservations = self._ev_grid_reservations() or {}
        reservation = reservations.get(self.entry_id or "", {})
        retained = NativeEVStopObservations(
            draw_at=timestamp(reservation.get("observed_load_at")),
            active_at=timestamp(reservation.get("observed_activity_at")),
            implicit_signal_clocks=self._native_ev_signal_clocks,
        )
        if not isinstance(self.hass, HomeAssistant):
            return retained
        limit_id = entry_data.get("ev_power_limit_entity") if preserve_control else None
        source_ids = tuple(dict.fromkeys(entity for entity in (*key, limit_id) if entity))
        on_evidence_changed = partial(on_feedback, False) if on_feedback is not None else None

        def retain_feedback_clock() -> None:
            if self._ev_feedback_clock_changed(dt_util.utcnow()) and on_evidence_changed is not None:
                on_evidence_changed()

        def retain_power(state: State | None, received_at: datetime | None = None) -> None:
            if state is None:
                return
            now = dt_util.utcnow()
            clock = self._ev_meter_clock(state, received_at)
            at = current_sample_reported_at(state, now, received_at=received_at, signal_clock=clock)
            draw: float | None
            if at is None:
                fallback = unverified_positive_power(state, now, received_at)
                if fallback is None:
                    retained.note_stop_receipt(state.entity_id, None, received_at or state.last_updated)
                    self.note_ev_grid_power_report(
                        state,
                        on_evidence_changed=on_evidence_changed,
                        received_at=received_at,
                    )
                    return
                draw, at = fallback
            else:
                draw = measured(state, now, "power")
            if draw == 0:
                receipt = state.last_updated if "sampled_at_utc" in state.attributes else at
                retained.note_stop_receipt(state.entity_id, at, receipt)
            else:
                retained.note_stop_receipt(state.entity_id, None, received_at or state.last_updated)
            if draw is None:
                return
            retained.note_draw(at, draw)
            if draw == 0 and on_feedback is None:
                return
            previous_activity = self.ev_grid_activity_at() if on_feedback is not None else None
            current = reservations.get(self.entry_id or "", {})
            previous_report_kw = current.get("observed_report_kw")
            if draw and current.get(EV_RESERVATION_EXTERNAL_BASELINE) is True:
                increased = self.sync_ev_grid_reservation(
                    power_state=state,
                    on_evidence_changed=on_evidence_changed,
                    received_at=received_at,
                )
            else:
                increased = self.note_ev_grid_power_report(
                    state,
                    on_evidence_changed=on_evidence_changed,
                    received_at=received_at,
                )
            if on_feedback is not None and (
                increased
                or self.ev_grid_activity_at() != previous_activity
                or current.get("observed_report_kw") != previous_report_kw
            ):
                on_feedback(increased)

        def retain_signal(state: State, previous: State | None, received_at: datetime | None = None) -> None:
            entity_id = state.entity_id
            now = dt_util.utcnow()
            explicit_sample = "sampled_at_utc" in state.attributes
            clock_changed = self._record_native_ev_signal_clock(
                entity_id,
                state,
                previous,
                key,
                received_at=received_at,
            )
            at = self.native_ev_signal_reported_at(state, now, received_at=received_at)
            stopped = (entity_id in (control_id, connection_id) and connection(state.state) is False) or (
                entity_id == charging_id and ev_charging_state_for_stop(state.state) is False
            )
            if stopped and at is not None:
                receipt = state.last_updated if explicit_sample else at
                retained.note_stop_receipt(entity_id, at, receipt)
            else:
                retained.note_stop_receipt(entity_id, None, received_at or state.last_updated)
            if at is None:
                return
            previous_activity = None if explicit_sample or clock_changed else getattr(previous, "state", None)
            active = ev_cap_may_become_active(
                entity_id,
                previous_activity,
                state.state,
                control_ids=(control_id,),
                charging_id=charging_id,
            )
            if active or stopped:
                retained.note_signal(at, active)
            if active:
                current = reservations.get(self.entry_id or "")
                if current is not None and current.get(EV_RESERVATION_EXTERNAL_BASELINE) is True:
                    capacity_changed = False if _note_ev_activity(current, at) else None
                else:
                    capacity_changed = self._retain_native_ev_activity(at)
                if capacity_changed is not None and on_feedback is not None:
                    on_feedback(capacity_changed)

        @callback
        def observe_change(event: Any) -> None:
            entity_id = event.data["entity_id"]
            state = event.data.get("new_state")
            if entity_id != power_id or state is None:
                retain_feedback_clock()
            if state is None:
                if entity_id != limit_id:
                    self._record_native_ev_signal_clock(entity_id, None, None, key)
                    retained.note_stop_receipt(entity_id, None, event.time_fired)
                return
            if entity_id == power_id:
                retain_power(state, state.last_updated)
                return
            previous = event.data.get("old_state")
            if entity_id != limit_id:
                retain_signal(state, previous, state.last_updated)
            if (
                limit_id is not None
                and on_feedback is not None
                and (
                    entity_id == limit_id
                    or ev_cap_may_become_active(
                        entity_id,
                        getattr(previous, "state", None),
                        state.state,
                        control_ids=(control_id, connection_id),
                        charging_id=charging_id,
                    )
                )
                and self.sync_ev_grid_reservation(
                    limit_state=state if entity_id == limit_id else None,
                    on_evidence_changed=on_evidence_changed,
                )
            ):
                on_feedback(True)

        @callback
        def observe_report(event: Any) -> None:
            state = event.data["new_state"]
            received_at = event.data["last_reported"]
            if event.data["entity_id"] == power_id:
                retain_power(state, received_at)
            else:
                retain_feedback_clock()
                if received_at < state.last_updated:
                    retain_signal(state, state, received_at)

        if source_ids:
            observations.callback(async_track_state_change_event(self.hass, source_ids, observe_change))
        if reports := tuple(dict.fromkeys(entity for entity in key if entity)):
            observations.callback(async_track_state_report_event(self.hass, reports, observe_report))
        if power_id:
            retain_power(self.hass.states.get(power_id))
        for entity_id in source_ids:
            if entity_id not in (power_id, limit_id) and (state := self.hass.states.get(entity_id)) is not None:
                retain_signal(state, None)
        return retained

    def _ev_stopped_power_limit_baseline(self, entry_data: dict[str, Any]) -> dict[str, Any] | None:
        """Use the lifecycle cap for a complete rollback on its original entity."""
        topology = self._owned_ev_control_topology()
        if topology is not None and topology.get("ev_power_limit_entity") != entry_data.get("ev_power_limit_entity"):
            return {}  # A different cap's ownership must be resolved on its original target.
        return cast("dict[str, Any] | None", self.store.data.get("ownership", {}).get("ev_smart_charging_state"))

    async def _async_save_provisional_ev_ownership(
        self,
        action: ControlAction,
        ev_entry_data: dict[str, Any],
    ) -> bool:
        """Persist actuator identity before an EV start crosses the service boundary."""
        ownership = dict(self.store.data.get("ownership", {}))
        if action.desired_state.get("power_limit"):
            number_id = ev_entry_data.get("ev_power_limit_entity")
            number_state = self.hass.states.get(number_id) if number_id and self.hass is not None else None
            original = dict(ownership.get("ev_smart_charging_state", {}))
            if number_state is not None and "ev_power_limit_entity" not in original:
                original["ev_power_limit_entity"] = number_state.state
                original["ev_power_limit_unit"] = number_state.attributes.get("unit_of_measurement")
                original["ev_power_ownership_version"] = 1
                ownership["ev_smart_charging_state"] = original
                ownership[_EV_COMMAND_ENTITY_OWNERSHIP_KEY] = _ev_command_entity_for_action(action, ev_entry_data)
                ownership[_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY] = _ev_control_topology(ev_entry_data)
                ownership.setdefault(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, self._ev_capacity_inputs(ev_entry_data))
                await self.store.async_save_ownership(ownership)
        if ownership.get("ev_smart_charging_state"):
            return False
        command_entity_id = _ev_command_entity_for_action(action, ev_entry_data)
        topology = _ev_control_topology(ev_entry_data)
        ownership[_EV_COMMAND_ENTITY_OWNERSHIP_KEY] = command_entity_id
        ownership[_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY] = topology
        ownership.setdefault(_EV_CAPACITY_INPUTS_OWNERSHIP_KEY, self._ev_capacity_inputs(ev_entry_data))
        if ownership != self.store.data.get("ownership", {}):
            await self.store.async_save_ownership(ownership)
        # Even unchanged actuator-only metadata belongs to this provisional
        # command and must be cleared if its reservation is safely released.
        return True

    def _expect_ev_start_feedback(self) -> None:
        """Expect one charging transition from the immediately following start."""
        confirmation_seconds = max(
            float(self.options.get(CONF_EV_CONFIRMATION_TIMEOUT_SECONDS, 30)),
            0.0,
        ) * (max(int(self.options.get(CONF_EV_CONFIRMATION_RETRIES, 1)), 0) + 1)
        self.ev_start_feedback_expected_until = dt_util.utcnow() + max(
            CONFLICT_DETECTION_WINDOW,
            timedelta(seconds=confirmation_seconds + 30),
        )

    async def _async_clear_provisional_ev_ownership(self) -> None:
        """Remove actuator-only ownership after a start is proven not to own power."""
        self.ev_start_feedback_expected_until = None
        ownership = dict(self.store.data.get("ownership", {}))
        if ownership.get("ev_smart_charging_state"):
            return
        for key in _EV_OWNERSHIP_KEYS:
            ownership.pop(key, None)
        await self.store.async_save_ownership(ownership)

    def _reconcile_ev_start_feedback_expectation(
        self,
        result: EVCommandResult,
    ) -> None:
        """Clear start feedback that cannot follow the completed command."""
        if not result.command_sent or result.rollback_succeeded is True:
            self.ev_start_feedback_expected_until = None

    async def _async_flush_provisional_state(self) -> None:
        """Make provisional recovery state durable before a device command."""
        async_flush = getattr(self.store, "async_flush", None)
        if callable(async_flush):
            await async_flush()

    async def _async_flush_ev_start_audit(self) -> None:
        """Persist dispatch evidence without delaying charger feedback or lease handling."""
        try:
            await self.store.async_flush()
        except Exception:  # noqa: BLE001 - audit I/O must remain independent of charger safety.
            _LOGGER.exception("Unable to save EV start dispatch evidence")

    async def _async_rollback_ev_start(
        self,
        previous_reservation: dict[str, Any] | None,
        previous_ownership: dict[str, Any],
        *,
        stopped: bool = False,
        command_sent: bool = False,
        previous_spending: dict[str, Any] | None = None,
        dispatch: _EVDispatch | None = None,
    ) -> None:
        """Revert the provisional claim, or clear it after a confirmed stop."""
        if dispatch is not None and not command_sent and not stopped:
            self.ev_start_feedback_expected_until = dispatch.previous_expected_start
        if stopped:
            self._release_ev_grid_reservation()
        elif previous_reservation is not None:
            self._restore_ev_grid_reservation(previous_reservation, cap_rollback_confirmed=command_sent)
        elif not self._retain_observed_ev_load_after_rollback(command_sent=command_sent):
            self._release_ev_grid_reservation()
        elif self.external_ev_grid_stop_confirmed():
            self._release_ev_grid_reservation()
        self._provisional_ev_capacity = None
        ownership = dict(self.store.data.get("ownership", {}))
        for key in _EV_OWNERSHIP_KEYS:
            if key in previous_ownership and not stopped:
                ownership[key] = previous_ownership[key]
            else:
                ownership.pop(key, None)
        async with self.store.async_delay_save():
            await self.async_persist_ev_grid_reservation()
            await self.store.async_save_ownership(ownership)
            if previous_spending is not None:
                telemetry = dict(self.store.data.get("ev_telemetry", {}))
                spending_fields = {"command_exposure", "lease_until", "emergency_spend"}
                if telemetry.keys() <= spending_fields | {"version"}:
                    spending_fields.add("version")
                for key in spending_fields:
                    if key in previous_spending:
                        telemetry[key] = previous_spending[key]
                    else:
                        telemetry.pop(key, None)
                await self.store.async_save_ev_telemetry(telemetry)
            if dispatch is not None and dispatch.new_manual_baseline and not command_sent:
                await self.store.async_save_ev_setting("ev_native_mode", {})
        await self._async_flush_provisional_state()

    async def _async_persist_provisional_hvac_main_state(
        self,
        main_state: dict[str, Any],
    ) -> None:
        """Persist evolving main rollback evidence before a thermostat command."""
        ownership = deepcopy(dict(self.store.data.get("ownership", {})))
        hvac_control = dict(ownership.get("hvac_control", {}))
        if main_state.get("off_start_restore_attempted") is False:
            # The adapter proved the attempt never dispatched an actuator.
            # Retire only the marker for the exact, still-owned recovery.
            for control in (hvac_control, hvac_control.get("attempt_snapshot", {})):
                saved = control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY)
                if (
                    isinstance(saved, dict)
                    and saved.get("off_start_restore_attempted")
                    and saved.get("off_start_memory") == main_state["off_start_memory"]
                ):
                    saved.pop("off_start_restore_attempted")
                    saved["zone_recovery_blocker"] = main_state["zone_recovery_blocker"]
                    ownership["hvac_control"] = hvac_control
                    await self.store.async_save_ownership(ownership)
                    await self._async_flush_provisional_state()
                    return
            return
        # Enrich remembered-mode evidence without replacing the original cycle
        # target with a later phase snapshot, including if we stop mid-command.
        baseline = dict(main_state)
        baseline.pop("off_start_restore_attempted", None)
        baseline.update(hvac_control.get(_HVAC_MAIN_STATE_OWNERSHIP_KEY, {}))
        if main_state.get("off_start_restore_attempted"):
            if main_state.get("off_start_memory") == baseline.get("off_start_memory"):
                baseline["off_start_restore_attempted"] = True
            else:
                attempt = deepcopy(hvac_control.get("attempt_snapshot", {}))
                attempt["main_state"] = deepcopy(main_state)
                hvac_control["attempt_snapshot"] = attempt
        hvac_control[_HVAC_MAIN_STATE_OWNERSHIP_KEY] = baseline
        ownership["hvac_control"] = hvac_control
        await self.store.async_save_ownership(ownership)
        await self._async_flush_provisional_state()

    async def _async_persist_provisional_hvac_manual_supersession(self) -> None:
        """Durably discard a main baseline superseded by a user command."""
        await self.async_persist_hvac_manual_supersessions(True, set())

    async def _async_persist_provisional_hvac_zone_supersession(
        self,
        entity_ids: set[str],
    ) -> None:
        """Durably discard zone baselines superseded by user commands."""
        await self.async_persist_hvac_manual_supersessions(
            False,
            entity_ids,
        )

    async def async_persist_hvac_manual_supersessions(
        self,
        main_superseded: bool,
        zone_entity_ids: set[str],
    ) -> None:
        """Atomically discard all user-superseded HVAC baselines."""
        owned_data = self._owned_hvac_entry_data()
        zone_entity_ids = superseded_entities(owned_data, zone_entity_ids)
        ownership = deepcopy(dict(self.store.data.get("ownership", {})))
        if not ownership.get("hvac_control"):
            return
        hvac_control = dict(ownership.get("hvac_control", {}))
        if main_superseded:
            hvac_control.pop(_HVAC_MAIN_STATE_OWNERSHIP_KEY, None)
            hvac_control.pop("main_state_committed", None)
        discard_superseded_confirmation(
            hvac_control,
            owned_data.get(CONF_DAIKIN_CLIMATE) if main_superseded else None,
            zone_entity_ids,
        )
        zone_states = dict(hvac_control.get("zone_states", {}))
        for entity_id in zone_entity_ids:
            zone_states.pop(entity_id, None)
        hvac_control["zone_states"] = zone_states
        ownership["hvac_control"] = hvac_control
        await self.store.async_save_ownership(ownership)
        await self._async_flush_provisional_state()

    async def _async_persist_hvac_confirmation(
        self,
        record: dict[str, Any] | None,
        *,
        restoration: bool = False,
    ) -> None:
        """Flush command uncertainty without replacing the original restoration baseline."""
        ownership = deepcopy(self.store.data.get("ownership", {}))
        control = ownership.setdefault("hvac_control", {})
        if record is None:
            control.pop("command_confirmation", None)
        else:
            control["command_confirmation"] = deepcopy(record)
            if closed := record.get("restore_closed_targets"):
                # Preserve observed clamps before the restored head can mask them.
                control["restore_closed_targets"] = dict(closed)
        await self.store.async_save_ownership(ownership)
        # Explicit disarm batches persistence until physical restoration has
        # completed. Its already durable baseline remains valid if disk fails.
        # Acquisition must still force the new intent durable before dispatch.
        if not restoration or (record and record.get("restore_closed_targets")):
            await self._async_flush_provisional_state()

    async def async_reconcile_hvac_cycle(self) -> None:
        """Retain late or reloaded mode feedback before planning or acquisition."""
        cycle = self.store.data.get("hvac_cycle", {})
        entity = self.entry_data.get(CONF_DAIKIN_CLIMATE)
        if cycle.get("entity_id") != entity or self.hass is None or not entity:
            return
        state = self.hass.states.get(entity)
        if not hvac_feedback_is_observed(state):
            return
        feedback_at = self.hvac_mode_feedback.mode_feedback_at(entity, state)
        updated = reconcile_cycle(
            cycle,
            dt_util.utcnow(),
            state.state,
            feedback_at,
            getattr(state, "last_reported", getattr(state, "last_updated", None)),
        )
        if updated != cycle:
            await self.store.async_save_hvac_cycle(updated)
            await self.store.async_flush()

    def _hvac_cycle_active(self, desired_mode: str | None, now: datetime) -> bool:
        cycle = self.store.data.get("hvac_cycle", {})
        entity = self.entry_data.get(CONF_DAIKIN_CLIMATE)
        if cycle.get("entity_id") != entity:
            return False
        state = self.hass.states.get(entity) if self.hass is not None and entity else None
        return cycle_active(
            cycle,
            now,
            int(self.options.get("hvac_min_cycle_minutes", 20)),
            desired_mode,
            state.state if hvac_feedback_is_observed(state) else None,
        )

    def _configure_pending_hvac_adapter(
        self,
        adapter: DaikinHVACAdapter,
        pending: dict[str, Any],
    ) -> Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]:
        """Wire one adapter to the shared pending-transaction protocol."""
        previous_intents: dict[str, dict[str, Any]] = {}

        def retire_cycle_intent(cycle: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
            updated = record_cycle(cycle, {**record, "stage": "not_dispatched"}, dt_util.utcnow())
            if updated != cycle and previous_intents.get(record["context_id"]):
                updated["pending"] = previous_intents[record["context_id"]]
            return updated

        cycle_callback = getattr(adapter, "set_cycle_callback", None)
        if callable(cycle_callback) and getattr(self, "store", None) is not None:
            cycle_transaction_contexts: set[str] = set()

            async def persist_cycle(record: dict[str, Any]) -> None:
                now = dt_util.utcnow()
                restoration = record.get("restoration") or "restore_main" in pending or "restore_zones" in pending
                mandatory = (
                    restoration
                    or record["service"] == "turn_off"
                    or (record["service"] == "set_hvac_mode" and record.get("requested", {}).get("hvac_mode") == "off")
                )
                if record["stage"] in {"intent", "dispatch"}:
                    desired_mode = (
                        "off"
                        if record["service"] == "turn_off"
                        else record.get("requested", {}).get("hvac_mode") or pending.get("hvac_mode")
                    )
                    current_cycle = self.store.data.get("hvac_cycle", {})
                    own_cycle = (
                        current_cycle.get("pending", {}).get("context_id") in cycle_transaction_contexts
                        or current_cycle.get("confirmed_context_id") in cycle_transaction_contexts
                    )
                    if not restoration and not own_cycle and self._hvac_cycle_active(desired_mode, now):
                        raise RuntimeError("hvac_min_cycle_active")
                    cycle_transaction_contexts.add(record["context_id"])
                current = self.store.data.get("hvac_cycle", {})
                if current.get("entity_id") != record["entity_id"]:
                    current = {}
                if record["stage"] == "intent":
                    prior = current.get("pending")
                    if not prior and record.get("prior_mode_intent"):
                        prior = record_cycle({}, {**record["prior_mode_intent"], "stage": "intent"}, now).get("pending")
                    previous_intents[record["context_id"]] = deepcopy(prior or {})
                updated = (
                    retire_cycle_intent(current, record)
                    if record["stage"] == "not_dispatched"
                    else record_cycle(current, record, now)
                )
                if updated != current:
                    try:
                        await self.store.async_save_hvac_cycle(updated)
                        if not mandatory:
                            await self.store.async_flush()
                    except Exception:  # noqa: BLE001 - persistence cannot prevent mandatory restoration.
                        if not mandatory:
                            raise
                        self.store.data["hvac_cycle"] = updated

            cycle = self.store.data.get("hvac_cycle", {})
            cycle_callback(
                persist_cycle,
                mode_feedback=self.hvac_mode_feedback,
                unresolved_mode=bool(
                    cycle.get("entity_id") == getattr(adapter, "entry_data", {}).get(CONF_DAIKIN_CLIMATE)
                    and isinstance(cycle.get("pending"), dict)
                ),
            )
        pending["deferred_zone_entities"] = adapter.deferred_zone_entities
        transaction_id = pending.setdefault("transaction_id", Context().id)

        def command_attribution() -> dict[str, Any]:
            return {
                "transaction_id": transaction_id,
                "phase": pending.get("phase") or "restoration",
                "requested_hvac_mode": pending.get("hvac_mode") or pending.get("restore_main", {}).get("hvac_mode"),
            }

        baseline = getattr(getattr(self, "store", None), "data", {}).get("ownership", {}).get("hvac_control", {})
        if isinstance(baseline, dict):
            pending.setdefault("lifecycle_id", baseline.get("lifecycle_id"))
            confirmation_callback = getattr(adapter, "set_confirmation_persistence_callback", None)
            if callable(confirmation_callback) and getattr(self, "store", None) is not None:
                restoration = "restore_main" in pending or "restore_zones" in pending
                cycle = self.store.data.get("hvac_cycle", {})
                head = getattr(adapter, "entry_data", {}).get(CONF_DAIKIN_CLIMATE)
                recovery = pending_hvac_confirmation(baseline.get("command_confirmation"), cycle, head)

                async def persist_confirmation(record: dict[str, Any] | None) -> dict[str, Any] | None:
                    if record is not None and record is not recovery and "transaction_id" not in record:
                        record = {
                            **record,
                            **command_attribution(),
                            "zone_targets": pending.get("restore_zones")
                            or self.store.data.get("ownership", {}).get("hvac_control", {}).get("zone_states", {}),
                            "mode_commands": deepcopy(pending.get("mode_commands", [])[-30:]),
                        }
                    await self._async_persist_hvac_confirmation(record, restoration=restoration)
                    return record

                confirmation_callback(persist_confirmation, recovery)
            abort_callback = getattr(adapter, "set_abort_main_state", None)
            if callable(abort_callback):
                abort_callback(dict(baseline.get("main_state", {})))
        self.hvac_feedback_commands = [
            item for item in getattr(self, "hvac_feedback_commands", []) if item["deadline"] > dt_util.utcnow()
        ]

        mode_commands = pending.setdefault("mode_commands", [])

        def mode_command_histories() -> list[list[dict[str, Any]]]:
            # Later transactions must also retire proof held by earlier targets.
            # Only target records hold histories, avoiding reference cycles.
            histories = [mode_commands]
            for item in self.hvac_feedback_commands:
                history = item.get("mode_commands")
                if (
                    history is not None
                    and item.get("service") == "set_temperature"
                    and not any(history is existing for existing in histories)
                ):
                    histories.append(history)
            return histories

        def record_command(record: dict[str, Any]) -> None:
            now = dt_util.utcnow()
            evidence = {**record, **command_attribution(), "lifecycle_id": pending.get("lifecycle_id")}
            store = getattr(self, "store", None)
            audit = getattr(store, "record_climate_event", None)
            if callable(audit):
                audit(evidence, now=now)
            if record["stage"] == "issued":
                # Failed writes leave the live cache. Retain their conflicts
                # on older head evidence for coupled zone feedback.
                for command in self.hvac_feedback_commands:
                    if command.get("entity_id") == adapter.entry_data.get(CONF_DAIKIN_CLIMATE) and command.get(
                        "service"
                    ) in {"set_hvac_mode", "set_temperature"}:
                        retired = command.setdefault("coupled_feedback_superseding_entities", [])
                        if record["entity_id"] not in retired:
                            retired.append(record["entity_id"])
                effect = "target" if record["service"] == "set_temperature" else "mode"
                self.hvac_feedback_commands[:] = [
                    item
                    for item in self.hvac_feedback_commands
                    if item["deadline"] > now
                    and not (
                        item["entity_id"] == record["entity_id"]
                        and ("target" if item["service"] == "set_temperature" else "mode") == effect
                    )
                ]
                zone_targets = pending.get("restore_zones") or getattr(store, "data", {}).get("ownership", {}).get(
                    "hvac_control", {}
                ).get("zone_states", {})
                self.hvac_feedback_commands.append(
                    {
                        **evidence,
                        "zone_targets": zone_targets,
                        "mode_commands": mode_commands if record["service"] == "set_temperature" else [],
                        "issued_at": now,
                        "deadline": now + timedelta(seconds=HVAC_ZONE_SETTLE_MAX_SECONDS),
                    }
                )
                if record["service"] in {"turn_on", "turn_off", "set_hvac_mode"}:
                    for commands in mode_command_histories():
                        # Retain intervening off commands even if an unconfirmed
                        # on follows, and preserve issue order when times tie.
                        commands.append(self.hvac_feedback_commands[-1])
                        del commands[:-30]
                del self.hvac_feedback_commands[:-30]
                pending["feedback_commands"] = self.hvac_feedback_commands
            elif record["stage"] == "readback_pending":
                for command in self.hvac_feedback_commands:
                    if command["context_id"] == record["context_id"]:
                        command["reconciling"] = True
            elif record["stage"] == "confirmed":
                for command in self.hvac_feedback_commands:
                    if (
                        command["context_id"] == record["context_id"]
                        and "confirmed_at" not in command
                        and command["issued_at"] <= now < command["deadline"]
                    ):
                        # Zone bounds may settle one device poll after head
                        # readback. Extend only the coupled clamp expectation;
                        # confirmed direct feedback still expires two minutes from issue.
                        command["confirmed_at"] = now
                        command["confirmed_mode"] = record.get("observed", {}).get("hvac_mode")
                        command["confirmed_observed"] = dict(record.get("observed", {}))
                        if (
                            command["entity_id"] == adapter.entry_data.get(CONF_DAIKIN_CLIMATE)
                            and command["service"] == "set_temperature"
                            and finite(command.get("requested", {}).get("temperature")) is not None
                        ):
                            command["deadline"] = min(
                                now + timedelta(seconds=HVAC_ZONE_SETTLE_SECONDS),
                                command["issued_at"] + timedelta(seconds=HVAC_ZONE_SETTLE_MAX_SECONDS),
                            )
            elif record.get("failure_category") == "CancelledError":
                self.hvac_feedback_commands.clear()
            elif record["stage"] == "service_failed":
                for commands in mode_command_histories():
                    for command in commands:
                        if command["context_id"] == record["context_id"]:
                            # Dispatch errors can occur after the device acts.
                            # Keep the superseding intent, never reuse its proof.
                            command["stage"] = "service_failed"
                # A readback timeout does not revoke an accepted command: Daikin
                # can publish its target during pending reconciliation. Keep
                # the original bounded expectation until a newer command for
                # that effect supersedes it, or a real manual change retires it.
                self.hvac_feedback_commands[:] = [
                    item for item in self.hvac_feedback_commands if item["context_id"] != record["context_id"]
                ]

        command_callback = getattr(adapter, "set_command_callback", None)
        if callable(command_callback):
            command_callback(record_command)
        adapter.set_manual_override_check(lambda: pending.get(_PENDING_HVAC_MANUAL_OVERRIDE_KEY) is True)
        adapter.set_manual_override_persistence_callback(self._async_persist_provisional_hvac_manual_supersession)
        adapter.set_zone_manual_override_check(
            lambda: {
                str(entity_id) for entity_id in pending.get(_PENDING_HVAC_MANUAL_ZONE_IDS_KEY, []) if str(entity_id)
            }
        )
        adapter.set_zone_manual_override_persistence_callback(self._async_persist_provisional_hvac_zone_supersession)
        adapter.set_manual_supersession_persistence_callback(self.async_persist_hvac_manual_supersessions)
        adapter.set_turn_on_feedback_callback(
            lambda expected: pending.__setitem__("turn_on_feedback_expected", expected)
        )
        adapter.set_coupled_zone_feedback_callback(
            lambda actuator_entity_id, expected_state, context_id: pending.__setitem__(
                "coupled_zone_feedback_expected",
                None
                if expected_state is None
                else {"actuator_entity_id": actuator_entity_id, "context_id": context_id, "state": expected_state},
            )
        )
        adapter.set_pending_main_restore_callback(
            lambda saved_state: pending.__setitem__("restore_main", dict(saved_state))
        )
        adapter.set_pending_zone_restore_callback(
            lambda saved_states: pending.__setitem__("restore_zones", dict(saved_states))
        )
        return retire_cycle_intent

    def _ev_entry_data_for_action(self, action: ControlAction) -> dict[str, Any]:
        """Use the owned actuator topology for any stop that can release it."""
        if _ev_action_is_safety_stop(action):
            ownership = self.store.data.get("ownership", {})
            if isinstance(ownership, dict) and isinstance(ownership.get(_EV_CONTROL_TOPOLOGY_OWNERSHIP_KEY), dict):
                return self._ev_restore_entry_data(ownership)
        return self.entry_data

    def _ev_grid_domain_data(self) -> dict[str, Any] | None:
        """Return shared in-memory EV coordination state."""
        hass_data = getattr(self.hass, "data", None)
        if not isinstance(hass_data, dict):
            return None
        domain_data = hass_data.setdefault(DOMAIN, {})
        return domain_data if isinstance(domain_data, dict) else None

    def _ev_grid_shedding_claim(self) -> str | None:
        """Return the entry holding the atomic shared-limit shedding claim."""
        domain_data = self._ev_grid_domain_data()
        if domain_data is None:
            return None
        claim = domain_data.get(_EV_GRID_SHEDDING_CLAIM_KEY)
        if not isinstance(claim, str) or not claim:
            return None
        reservations = domain_data.get("ev_grid_reservations")
        if not isinstance(reservations, dict) or claim not in reservations:
            domain_data.pop(_EV_GRID_SHEDDING_CLAIM_KEY, None)
            return None
        config_entries = getattr(self.hass, "config_entries", None)
        async_entries = getattr(config_entries, "async_entries", None)
        if callable(async_entries):
            loaded_ids = {
                str(getattr(entry, "entry_id", ""))
                for entry in async_entries(DOMAIN)
                if getattr(entry, "runtime_data", None) is not None
            }
            if claim not in loaded_ids:
                # Retain the uncertain load, but let a loaded entry shed its own
                # controllable reservation when that can restore the limit.
                domain_data.pop(_EV_GRID_SHEDDING_CLAIM_KEY, None)
                return None
        return claim

    def _set_ev_grid_shedding_claim(self, entry_id: str) -> None:
        """Atomically claim shared-limit shedding for one planner entry."""
        domain_data = self._ev_grid_domain_data()
        if domain_data is not None:
            domain_data[_EV_GRID_SHEDDING_CLAIM_KEY] = entry_id

    def _clear_ev_grid_shedding_claim(self, entry_id: str) -> None:
        """Clear this entry's shared-limit shedding claim."""
        domain_data = self._ev_grid_domain_data()
        if domain_data is not None and domain_data.get(_EV_GRID_SHEDDING_CLAIM_KEY) == entry_id:
            domain_data.pop(_EV_GRID_SHEDDING_CLAIM_KEY, None)

    def _discard_stale_ev_grid_reservations(self, reservations: dict[str, dict[str, Any]]) -> None:
        """Discard reservations whose config entry is no longer loaded."""
        config_entries = getattr(self.hass, "config_entries", None)
        async_entries = getattr(config_entries, "async_entries", None)
        if not callable(async_entries):
            return
        loaded_ids = {
            str(getattr(entry, "entry_id", ""))
            for entry in async_entries(DOMAIN)
            if getattr(entry, "runtime_data", None) is not None
        }
        for entry_id in set(reservations) - loaded_ids:
            reservation = reservations.get(entry_id)
            if isinstance(reservation, dict) and reservation.get(EV_RESERVATION_RETAIN_WHEN_UNLOADED) is True:
                continue
            reservations.pop(entry_id, None)

    @staticmethod
    def _rejection_reason(plan: EnergyPlan) -> str | None:
        if plan.mode == PlannerMode.DISABLED:
            return "planner_disabled"
        if plan.mode == PlannerMode.ACTIVE_DEGRADED:
            return "input_health_degraded"
        return None

    def _ownership_from_store(self) -> OwnershipState:
        data = dict(self.store.data.get("ownership", {}))
        hvac_control = data.get("hvac_control")
        return OwnershipState(
            enphase_profile=data.get("enphase_profile"),
            enphase_profile_changed_at=parse_datetime(data.get("enphase_profile_changed_at")),
            climate_automations=dict(data.get("climate_automations", {})),
            ev_smart_charging_state=dict(data.get("ev_smart_charging_state", {})),
            hvac_control_phase=(
                str(hvac_control.get("phase"))
                if isinstance(hvac_control, dict) and hvac_control.get("phase") is not None
                else None
            ),
            planner_takeover_started_at=parse_datetime(data.get("planner_takeover_started_at")),
            manual_hvac_override_expires_at=parse_datetime(data.get("manual_hvac_override_expires_at")),
        )


def _ev_action_is_safety_stop(action: ControlAction) -> bool:
    """Return whether an EV action is attempting to remove charger power."""
    return action.asset == ActionAsset.EV and not _ev_action_wants_power(action)


def _ev_action_is_owned_safety_stop(action: ControlAction) -> bool:
    """Return whether an EV stop is releasing planner-owned charger power."""
    return _ev_action_is_safety_stop(action) and bool(
        action.desired_state.get("ev_safety_stop") or action.desired_state.get("input_health_safety_stop")
    )


def _ev_result_proves_safe(result: Any) -> bool:
    """Return whether an EV result proves a stopped or restored safe state."""
    marker = getattr(result, "safe_state_confirmed", _MISSING)
    if marker is not _MISSING:
        return marker is True or getattr(result, "rollback_succeeded", None) is True
    # Compatibility for custom/legacy adapters that predate explicit safe-state
    # confirmation. Native adapter results always provide the marker.
    return (
        bool(getattr(result, "applied", False))
        or getattr(
            result,
            "rollback_succeeded",
            None,
        )
        is True
    )


def _normalized_ev_stop_result(
    result: EVCommandResult,
    *,
    require_safe: bool,
) -> EVCommandResult:
    """Normalize manual-stop success when a safe state is authoritative."""
    safe_state_confirmed = _ev_result_proves_safe(result)
    raw_applied = result.applied
    applied = safe_state_confirmed if require_safe else raw_applied or safe_state_confirmed
    reason = result.reason
    if safe_state_confirmed and not raw_applied:
        reason = "ev_safe_stop_compensated"
    elif require_safe and raw_applied and not safe_state_confirmed:
        reason = "ev_stop_not_confirmed"
    if applied == raw_applied and reason == result.reason:
        return result
    return EVCommandResult(
        applied,
        reason,
        result.pre_state,
        result.post_state,
        command_sent=result.command_sent,
        rollback_succeeded=result.rollback_succeeded,
        safe_state_confirmed=result.safe_state_confirmed,
    )


def _ev_control_topology(entry_data: dict[str, Any]) -> dict[str, str]:
    """Return the EV actuator mapping that created planner ownership."""
    return {
        key: value for key in _EV_CONTROL_TOPOLOGY_KEYS if isinstance((value := entry_data.get(key)), str) and value
    }


def _external_ev_topology(reservation: Any) -> dict[str, str] | None:
    if isinstance(reservation, dict) and reservation.get(EV_RESERVATION_EXTERNAL_BASELINE) is True:
        topology = reservation.get(EV_RESERVATION_EXTERNAL_TOPOLOGY)
        if isinstance(topology, dict):
            result = _ev_control_topology(topology)
            connected_id = topology.get(CONF_EV_CONNECTED)
            if isinstance(connected_id, str) and connected_id:
                result[CONF_EV_CONNECTED] = connected_id
            return result
    return None


def _external_ev_limit_supported(
    hass: HomeAssistant | None,
    topology: dict[str, Any],
    observed_load_kw: float,
) -> bool:
    """Require connection and evidence of activity before counting an external cap."""
    from .ev import ev_charging_state_proves_active

    if connection(state_value(hass, topology.get(CONF_EV_CONNECTED))) is False:
        return False
    if observed_load_kw > 0:
        return True
    charging = state_value(hass, topology.get(CONF_EV_CHARGING))
    control = topology.get(CONF_EV_CHARGER) or topology.get(CONF_EV_SMART_CHARGING)
    return ev_charging_state_proves_active(charging) or (
        charging in STATE_UNKNOWN_VALUES and connection(state_value(hass, control)) is True
    )


def _ev_stop_inputs(topology: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    control = topology.get(CONF_EV_CHARGER) or topology.get(CONF_EV_SMART_CHARGING)
    if control and control.split(".", 1)[0] not in {"switch", "input_boolean"}:
        control = None
    return control, topology.get(CONF_EV_CHARGING), topology.get("ev_power_entity")


def _planner_controlled_ev_reservation(value: Any) -> bool:
    """Return whether a reservation still represents planner stop authority."""
    return isinstance(value, dict) and value.get(EV_RESERVATION_EXTERNAL_BASELINE) is not True


def _note_ev_activity(reservation: dict[str, Any], at: datetime) -> bool:
    previous = timestamp(reservation.get("observed_activity_at"))
    if previous is not None and at <= previous:
        return False
    reservation["observed_activity_at"] = at.isoformat()
    return True


def _raise_ev_draw_reservation(reservation: dict[str, Any], draw: float) -> bool:
    reservation["observed_load_kw"] = max(_positive_float(reservation.get("observed_load_kw")), draw)
    if draw <= _positive_float(reservation.get("load_kw")):
        return False
    reservation["load_kw"] = draw
    reservation.pop("confirmed_power_limit", None)
    return True


def _note_ev_draw_report(
    reservation: dict[str, Any],
    observed: float | None,
    reported: datetime | None,
) -> bool:
    if not observed or reported is None:
        return False
    observed_at = timestamp(reservation.get("observed_load_at"))
    if observed_at is None or reported > observed_at:
        reservation["observed_load_at"] = reported.isoformat()
        reservation["observed_report_kw"] = observed
        return True
    if reported != observed_at:
        return False
    previous = reservation.get("observed_report_kw")
    retained_kw = (
        _positive_float(previous)
        or _positive_float(
            reservation.get("observed_load_kw"),
        )
        or _positive_float(reservation.get("load_kw"))
    )
    report_kw = max(retained_kw, observed)
    reservation["observed_report_kw"] = report_kw
    return bool(report_kw != previous)


def _ev_cap_report_is_current(reservation: dict[str, Any], limit_kw: float, reported: datetime) -> bool:
    activity_at = timestamp(reservation.get("observed_activity_at"))
    if activity_at is not None and reported <= activity_at:
        return False
    latest_draw = timestamp(reservation.get("observed_load_at"))
    if latest_draw is None or reported > latest_draw:
        return True
    latest_kw = finite(reservation.get("observed_report_kw"))
    return reported == latest_draw and latest_kw is not None and latest_kw <= limit_kw + 0.01


def _record_ev_cap_confirmation(
    reservation: dict[str, Any],
    limit_kw: float,
    reported: datetime,
    provisional: _ProvisionalEVCapacity | None = None,
) -> None:
    """Retain enough evidence to reopen a reduction disputed at the same source time."""
    pending = reservation.pop("pending_power_limit", None)
    previous = reservation.get("cap_reduction")
    previous_clock_invalid = isinstance(previous, dict) and previous.get(EV_CAP_FEEDBACK_CLOCK_INVALID) is True
    if isinstance(pending, dict):
        if (
            isinstance(previous, dict)
            and not previous_clock_invalid
            and previous["cap_kw"] == limit_kw
            and timestamp(previous.get("confirmed_at")) == reported
        ):
            # The listener can consume the report while the adapter is still
            # finishing a real write. Keep the peak that same report retired.
            reservation["cap_reduction"] = {**previous, "pending_limit": dict(pending)}
        else:
            prior_load = _positive_float(reservation.get("load_kw"))
            retained_load = (
                prior_load
                if provisional is None
                else max(
                    provisional.retained_load_kw,
                    _positive_float(reservation.get("observed_load_kw")),
                    _positive_float(reservation.get("observed_limit_kw")),
                )
            )
            reservation["cap_reduction"] = {
                "prior_load_kw": prior_load,
                "retained_load_kw": retained_load,
                "cap_kw": limit_kw,
                "confirmed_at": reported.isoformat(),
                "prior_confirmation_at": None
                if previous_clock_invalid
                else reservation.get("confirmed_power_at")
                or (previous.get("confirmed_at") if isinstance(previous, dict) else None),
                "prior_confirmed_cap_kw": None
                if previous_clock_invalid
                else reservation.get("confirmed_cap_kw")
                or (previous.get("cap_kw") if isinstance(previous, dict) else None),
                "pending_limit": dict(pending),
            }
            if isinstance(previous, dict):
                reservation["cap_reduction"]["history"] = _ev_cap_history(previous)
    else:
        reservation.pop("cap_reduction", None)
    if provisional is not None:
        provisional.retained_load_kw = limit_kw
    reservation["load_kw"] = limit_kw
    reservation["observed_load_kw"] = limit_kw
    reservation["confirmed_power_at"] = reported.isoformat()
    reservation["confirmed_cap_kw"] = limit_kw
    reservation.pop(EV_RETIRED_CAP_KW, None)
    reservation["confirmed_power_limit"] = True
    reservation.pop("observed_limit_kw", None)


def _ev_cap_history(previous: dict[str, Any]) -> list[dict[str, Any]]:
    """Bound older reversible proofs and fold excess records into a safe floor."""
    head = {key: value for key, value in previous.items() if key != "history"}
    history = [head, *previous.get("history", ())]
    if len(history) > MAX_EV_CAP_HISTORY:
        dropped = history.pop()
        history[-1] = {
            **history[-1],
            "prior_load_kw": max(
                history[-1]["prior_load_kw"],
                dropped["prior_load_kw"],
                dropped.get("disputed_load_kw", 0),
            ),
            "retained_load_kw": max(
                history[-1]["retained_load_kw"],
                dropped["retained_load_kw"],
                dropped.get("disputed_load_kw", 0),
            ),
            "prior_confirmation_at": None,
            "prior_confirmed_cap_kw": None,
        }
    return history


def _retained_ev_cap_proof(proof: dict[str, Any]) -> dict[str, Any]:
    """Drop the rejected acquisition's speculative load from fallback evidence."""
    retained = {**proof, "prior_load_kw": proof["retained_load_kw"]}
    if history := proof.get("history"):
        retained["history"] = [{**older, "prior_load_kw": older["retained_load_kw"]} for older in history]
    return retained


def _copy_retained_ev_cap_evidence(reservation: dict[str, Any], current: dict[str, Any]) -> None:
    for key in (
        "pending_power_limit",
        "confirmed_power_limit",
        "confirmed_power_at",
        "confirmed_cap_kw",
        "observed_limit_kw",
        "cap_reduction",
        EV_RETIRED_CAP_KW,
    ):
        if key not in current:
            reservation.pop(key, None)
        elif key == "cap_reduction":
            reservation[key] = _retained_ev_cap_proof(current[key])
        else:
            reservation[key] = current[key]


def _ev_cap_readback_changes_proof(proof: dict[str, Any], observed: float, reported: datetime) -> bool:
    confirmed_at = timestamp(proof.get("confirmed_at"))
    if confirmed_at == reported:
        return observed > max(
            _positive_float(proof.get("cap_kw")) + 0.01,
            _positive_float(proof.get("disputed_load_kw")),
        )
    prior = timestamp(proof.get("prior_confirmation_at"))
    return (
        confirmed_at is not None
        and reported < confirmed_at
        and (prior is None or reported > prior)
        and observed > _positive_float(proof.get("retained_load_kw"))
    )


def _retain_ev_cap_readback(
    reservation: dict[str, Any],
    observed: float | None,
    reported: datetime | None,
    provisional: _ProvisionalEVCapacity | None = None,
) -> bool:
    reduction = reservation.get("cap_reduction")
    if not isinstance(reduction, dict) or observed is None or reported is None:
        return False
    retained = _ev_cap_proof_with_readback(reduction, observed, reported)
    history = reduction.get("history", ())
    updated_history = None
    for index, proof in enumerate(history):
        updated = _ev_cap_proof_with_readback(proof, observed, reported)
        if updated is not proof:
            if updated_history is None:
                updated_history = list(history)
            updated_history[index] = updated
    if updated_history is not None:
        retained = {**retained, "history": updated_history}
    if retained is reduction:
        return False
    if retained.get("disputed_load_kw"):
        retained_load = _reopen_ev_cap_reduction(reservation, retained)
        if provisional is not None:
            provisional.retained_load_kw = max(provisional.retained_load_kw, retained_load)
    else:
        reservation["cap_reduction"] = retained
    return True


def _ev_cap_proof_with_readback(proof: dict[str, Any], observed: float, reported: datetime) -> dict[str, Any]:
    if not _ev_cap_readback_changes_proof(proof, observed, reported):
        return proof
    if reported == timestamp(proof.get("confirmed_at")):
        return {**proof, "disputed_load_kw": observed}
    # A still-valid proof retired the earlier draw. Keep it for fallback.
    return {**proof, "prior_load_kw": max(proof["prior_load_kw"], observed), "retained_load_kw": observed}


def _reopen_ev_cap_reduction(reservation: dict[str, Any], reduction: dict[str, Any]) -> float:
    clock_invalid = reduction.get(EV_CAP_FEEDBACK_CLOCK_INVALID) is True
    if not clock_invalid:
        reservation.setdefault("pending_power_limit", reduction["pending_limit"])
    reservation.pop("confirmed_power_limit", None)
    disputed_load = _positive_float(reduction.get("disputed_load_kw"))
    load = max(_positive_float(reservation.get("load_kw")), reduction["prior_load_kw"], disputed_load)
    retained_load = max(_positive_float(reduction.get("retained_load_kw")), disputed_load)
    history = reduction.get("history", ())
    prior_confirmation = reduction.get("prior_confirmation_at")
    prior_cap = reduction.get("prior_confirmed_cap_kw")
    reservation.pop("cap_reduction", None)
    for index, proof in enumerate(history):
        if not (disputed_load := proof.get("disputed_load_kw")):
            reservation["cap_reduction"] = {**proof, "history": history[index + 1 :]}
            break
        load = max(load, disputed_load, proof["prior_load_kw"])
        retained_load = max(
            retained_load,
            _positive_float(disputed_load),
            _positive_float(proof.get("retained_load_kw")),
        )
        prior_confirmation = proof.get("prior_confirmation_at")
        prior_cap = proof.get("prior_confirmed_cap_kw")
    if prior_confirmation is None:
        reservation.pop("confirmed_power_at", None)
        if not clock_invalid:
            reservation.pop("confirmed_cap_kw", None)
    else:
        reservation["confirmed_power_at"] = prior_confirmation
        reservation["confirmed_cap_kw"] = prior_cap
    reservation["load_kw"] = load
    return retained_load


def _restored_ev_baseline_is_active(saved_state: dict[str, Any]) -> bool:
    """Return whether restoration intentionally leaves persistent charger power on."""
    return any(
        str(saved_state.get(key, "")).strip().lower() in {"on", "true", "1"}
        for key in (CONF_EV_CHARGER, CONF_EV_SMART_CHARGING)
    )


def _command_rate_limit_key(action: ControlAction) -> str:
    """Return the command cooldown key for an action."""
    if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return EXPORT_ASSET
    return f"{action.asset}:{action.kind}"


def _inside_execution_window(action: PlanAction, now: datetime) -> bool:
    """Also enforce the exclusive end of any AI-controlled window."""
    return _action_window_contains(action, now) and (
        AI_END not in action.desired_state or now < action.execute_not_after
    )


def _service_target_for_action(action: ControlAction, entry_data: dict[str, Any]) -> str | None:
    """Return the configured Home Assistant target an action would touch."""
    if action.asset == ActionAsset.EV:
        return ev_charger_control_entity(entry_data)
    if action.asset == ActionAsset.DAIKIN:
        return entry_data.get(CONF_DAIKIN_CLIMATE)
    if action.asset == ActionAsset.ENPHASE_EXPORT_LIMIT:
        return entry_data.get(CONF_ENPHASE_EXPORT_LIMIT_ENTITY)
    if action.asset == ActionAsset.ENPHASE:
        entity = entry_data.get(CONF_ENPHASE_PROFILE)
        service = _profile_control_service_for_target(entry_data, entity)
        if service and entity:
            return f"{service}:{entity}"
        return service or entity
    return None


def _ev_command_entity_for_action(
    action: ControlAction,
    entry_data: dict[str, Any],
) -> str | None:
    """Return the EV control that the adapter actually commands for an action."""
    if action.desired_state.get("keep_charger_on"):
        return ev_charger_control_entity(entry_data)
    return _service_target_for_action(action, entry_data)


def _entity_id_from_service_target(target: str | None) -> str | None:
    """Return an entity ID from a service target string."""
    if not target:
        return None
    text = str(target)
    if ":" in text:
        text = text.split(":", 1)[1]
    return text if "." in text else None


def _latest_applied_audit_for_asset(
    audit: Any,
    asset: ActionAsset,
    now: datetime,
    *,
    persistent: bool = False,
    selector: str | None = None,
) -> dict[str, Any] | None:
    """Return the latest recent applied audit row for an asset."""
    if not isinstance(audit, list):
        return None
    cutoff = None if persistent else now - CONFLICT_DETECTION_WINDOW
    legacy = None
    for item in reversed(audit):
        if not isinstance(item, dict) or item.get("asset") != str(asset):
            continue
        if item.get("result") != str(OutcomeResult.APPLIED) and not (
            asset == ActionAsset.ENPHASE and item.get("result") == str(OutcomeResult.RESTORED)
        ):
            continue
        attempted_at = parse_datetime(item.get("attempted_at"))
        if attempted_at is None or (cutoff is not None and attempted_at < cutoff):
            continue
        if selector is not None:
            target = _entity_id_from_service_target(item.get("service_target"))
            if target is None:
                legacy = legacy or item
            if target != selector:
                continue
        return item
    return legacy


def _pause_rejection_reason(value: Any, action: ControlAction, now: datetime) -> str | None:
    """Return shared fail-closed pause reason for an action."""
    return control_pause_reason(value, now, asset=str(action.asset))


def _ev_safety_stop_attempt_limit_reached(
    audit: Any,
    now: datetime,
    *,
    additional_failures: int = 0,
) -> bool:
    """Bound failed automatic EV safety-stop commands over a rolling day."""
    cutoff = as_utc(now) - EV_SAFETY_STOP_RETRY_WINDOW
    failures = max(int(additional_failures), 0)
    failures += sum(attempt >= cutoff for attempt in _ev_safety_stop_failure_times(audit))
    return failures >= MAX_EV_SAFETY_STOP_ATTEMPTS_PER_24H


def _ev_safety_stop_backoff_active(
    audit: Any,
    now: datetime,
    *,
    limits: Any = None,
) -> bool:
    """Retain EV safety-stop backoff even if another asset overwrites the shared pause."""
    stored = limits if isinstance(limits, dict) else {}
    persisted_failure = parse_utc_datetime(stored.get(_EV_SAFETY_STOP_FAILED_AT_KEY))
    latest_failure = persisted_failure or _latest_ev_safety_stop_failure_at(audit)
    if latest_failure is None:
        return False
    normalized_now = as_utc(now)
    confirmed_at = parse_datetime(stored.get(_EV_SAFE_STOP_CONFIRMED_AT_KEY))
    if confirmed_at is not None:
        normalized_confirmed = confirmed_at.replace(tzinfo=UTC) if confirmed_at.tzinfo is None else confirmed_at
        if latest_failure <= normalized_confirmed <= normalized_now:
            return False
    return normalized_now < latest_failure + ACTION_BACKOFF_DURATION


def _ev_safety_stop_block_active(limits: Any, now: datetime) -> bool:
    """Return whether the dedicated persisted EV safety-stop retry block is active."""
    if not isinstance(limits, dict):
        return False
    blocked_until = parse_utc_datetime(limits.get(_EV_SAFETY_STOP_BLOCKED_UNTIL_KEY))
    return blocked_until is not None and as_utc(now) < blocked_until


def _latest_ev_safety_stop_failure_at(audit: Any) -> datetime | None:
    """Return the latest persisted failed automatic EV safety-stop time."""
    return max(_ev_safety_stop_failure_times(audit), default=None)


def _ev_safety_stop_failure_times(audit: Any) -> Iterator[datetime]:
    """Yield UTC timestamps for failed automatic EV safety stops in audit order."""
    if not isinstance(audit, list):
        return
    for item in audit:
        if not isinstance(item, dict):
            continue
        desired_state = item.get("desired_state")
        if (
            item.get("asset") != str(ActionAsset.EV)
            or item.get("kind") != str(ActionKind.EV_STOP)
            or item.get("result") != str(OutcomeResult.FAILED)
            or not isinstance(desired_state, dict)
            or desired_state.get("ev_safety_stop") is not True
        ):
            continue
        if (attempted_at := parse_utc_datetime(item.get("attempted_at"))) is not None:
            yield attempted_at


def _device_control_disabled_reason(asset: ActionAsset, options: dict[str, Any]) -> str | None:
    """Return device-specific disabled reason."""
    option_by_asset = {
        ActionAsset.EV: (CONF_EV_CONTROL_ENABLED, "ev_control_disabled"),
        ActionAsset.DAIKIN: (CONF_CLIMATE_CONTROL_ENABLED, "climate_control_disabled"),
        ActionAsset.ENPHASE: (CONF_ENPHASE_CONTROL_ENABLED, "enphase_control_disabled"),
        ActionAsset.ENPHASE_EXPORT_LIMIT: (CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED, "export_limit_control_disabled"),
    }
    option_key, reason = option_by_asset[asset]
    return None if strict_bool(options.get(option_key), default=False) else reason


def _daily_action_cap_reason(asset: ActionAsset, options: dict[str, Any], audit: Any, now: datetime) -> str | None:
    """Return daily action cap rejection reason for an asset."""
    option_by_asset = {
        ActionAsset.EV: (CONF_MAX_DAILY_EV_ACTIONS, "ev_daily_action_cap_reached"),
        ActionAsset.DAIKIN: (CONF_MAX_DAILY_CLIMATE_ACTIONS, "climate_daily_action_cap_reached"),
        ActionAsset.ENPHASE: (CONF_MAX_DAILY_ENPHASE_ACTIONS, "enphase_daily_action_cap_reached"),
        ActionAsset.ENPHASE_EXPORT_LIMIT: (CONF_MAX_DAILY_EXPORT_LIMIT_ACTIONS, EXPORT_ACTION_CAP_REACHED),
    }
    option_key, reason = option_by_asset[asset]
    cap = int(options.get(option_key, 0) or 0)
    if cap <= 0:
        return None
    if not isinstance(audit, list):
        return None
    budget = action_budget(audit, options, now, str(asset))
    return reason if budget["used"] >= cap else None


def _restore_notification_message(reason: str) -> str:
    """Return a compact, redacted actionable restore-failure message."""
    clean = " ".join(str(reason).replace("\n", " ").split())
    if len(clean) > 500:
        clean = f"{clean[:497]}..."
    return (
        "Some planner-owned controls could not be restored. Check the mapped devices and retry. "
        f"Reason: {clean or 'not specified'}."
    )


def _plan_fallback_message(plan: EnergyPlan, summary: str, reason_codes: list[str]) -> str:
    """Return a compact, redacted plan fallback notification message."""
    codes = ", ".join(reason_codes[:8]) or "not specified"
    return f"{summary} Reason codes: {_truncate_notification_text(codes, 300)}."


def _actionable_input_issues(issues: list[str]) -> list[str]:
    """Return configuration/capability issues that normally require user action."""
    actionable_markers = (
        "_not_configured",
        "_invalid",
        "_unsupported",
        "_unavailable",
        "_forecast_failed",
        "_forecast_stale",
        "history_limit_exceeded",
        "unexpected_domain",
        "unknown_unit",
    )
    return [code for code in _clean_reason_codes(issues) if any(marker in code for marker in actionable_markers)]


def _clean_reason_codes(codes: list[str]) -> list[str]:
    cleaned: list[str] = []
    for code in codes:
        value = " ".join(str(code).replace("\n", " ").split())
        if not value:
            continue
        cleaned.append(_truncate_notification_text(value, 80))
    return cleaned


def _truncate_notification_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return f"{value[: max(limit - 3, 0)]}..."


def _restored_hvac_mode_commands(value: Any) -> list[dict[str, Any]]:
    """Rehydrate bounded activation proof; malformed history grants no authority."""
    if not isinstance(value, list):
        return []
    history: list[dict[str, Any]] = []
    for item in value[-30:]:
        if not isinstance(item, dict):
            return []
        issued = timestamp(item.get("issued_at"))
        confirmed = timestamp(item.get("confirmed_at"))
        if issued is None or ("confirmed_at" in item and confirmed is None):
            return []
        restored = {**item, "issued_at": issued}
        if confirmed is not None:
            restored["confirmed_at"] = confirmed
        history.append(restored)
    return history


def _ev_expected_refusal(result: EVCommandResult) -> bool:
    """Expected waiting is distinct from an unconfirmed compensation failure."""
    return result.reason == "ev_vehicle_suspended" and (not result.command_sent or result.safe_state_confirmed is True)
