"""Tests for executor capability gates."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import Context, CoreState
from homeassistant.helpers import entity_registry
from homeassistant.util import dt as dt_util

from custom_components.ha_energy_planner import executor as executor_module
from custom_components.ha_energy_planner import notifications as notifications_module
from custom_components.ha_energy_planner.const import (
    CONF_AMBER_IMPORT_PRICE,
    CONF_BYPASS_SAFETY_GATES,
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_CLIMATE_ZONES,
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_DAIKIN_CLIMATE,
    CONF_DEFAULT_READY_BY,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_PROFILE_CONTROL_SERVICE,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CHARGER,
    CONF_EV_CHARGER_START,
    CONF_EV_CHARGER_STOP,
    CONF_EV_CHARGING,
    CONF_EV_CONFIRMATION_RETRIES,
    CONF_EV_CONFIRMATION_TIMEOUT_SECONDS,
    CONF_EV_CONNECTED,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_SMART_CHARGING,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    CONF_MAX_DAILY_CLIMATE_ACTIONS,
    CONF_MAX_DAILY_ENPHASE_ACTIONS,
    CONF_MAX_DAILY_EV_ACTIONS,
    CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED,
    CONF_PLANNING_INTERVAL_MINUTES,
    CONF_PV_FORECAST,
    DEFAULT_OPTIONS,
    HVAC_DRY_RELEASE_DURING_OFF_START,
    HVAC_DRY_TAKEOVER_SUMMARY,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
    HVAC_PENDING_AUTOMATION_OFF,
)
from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator
from custom_components.ha_energy_planner.executor import (
    Executor,
    _actionable_input_issues,
    _clean_reason_codes,
    _daily_action_cap_reason,
    _device_control_disabled_reason,
    _ev_command_entity_for_action,
    _ev_safety_stop_attempt_limit_reached,
    _ev_safety_stop_backoff_active,
    _ev_safety_stop_block_active,
    _pause_rejection_reason,
    _plan_fallback_message,
    _profile_control_service_for_target,
    _restore_notification_message,
    _service_target_for_action,
)
from custom_components.ha_energy_planner.hvac_adapter import DaikinHVACAdapter
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    ActionOutcome,
    DecisionContext,
    DecisionSlot,
    EnergyPlan,
    InputHealth,
    OccupancyState,
    OutcomeResult,
    Override,
    PlanAction,
    PlannerMode,
)
from custom_components.ha_energy_planner.preflight import _runtime_control_area_report, production_evidence_fingerprint


class _HVACAdapterDouble(DaikinHVACAdapter):
    """Fake device behavior with the real adapter's persistence-hook contract."""

    @property
    def deferred_zone_entities(self) -> list[str]:
        return []

    def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, Any]]:
        return {}, {}

    def main_takeover_snapshot(self) -> dict[str, Any]:
        return {}

    def observe_takeover_capability(self, desired_state: dict[str, Any] | None = None) -> list[str]:
        return []


def test_only_actionable_load_forecast_failures_request_notifications() -> None:
    assert _actionable_input_issues(["household_load_entity_forecast_learning"]) == []
    assert _actionable_input_issues(["household_load_entity_forecast_degraded"]) == []
    assert _actionable_input_issues(["household_load_entity_forecast_failed"]) == [
        "household_load_entity_forecast_failed"
    ]
    assert _actionable_input_issues(["household_load_entity_forecast_stale"]) == [
        "household_load_entity_forecast_stale"
    ]


def test_failed_ev_safety_stop_retries_are_bounded_over_a_rolling_day() -> None:
    now = datetime(2026, 12, 12, tzinfo=UTC)
    failed_stop = {
        "asset": "ev",
        "kind": "ev_stop",
        "result": "failed",
        "attempted_at": now,
        "desired_state": {"ev_safety_stop": True},
    }

    assert _ev_safety_stop_attempt_limit_reached([failed_stop, failed_stop], now) is False
    assert (
        _ev_safety_stop_attempt_limit_reached(
            [failed_stop, failed_stop],
            now,
            additional_failures=1,
        )
        is True
    )
    assert _ev_safety_stop_attempt_limit_reached([failed_stop] * 3, now) is True
    boundary = {**failed_stop, "attempted_at": "2026-12-11T11:00:00+11:00"}
    audit = [failed_stop, boundary, {**failed_stop, "attempted_at": "invalid"}, failed_stop]
    assert _ev_safety_stop_attempt_limit_reached(audit, now)
    assert not _ev_safety_stop_attempt_limit_reached(audit, now + timedelta(seconds=1))
    assert _ev_safety_stop_backoff_active(audit, now)
    assert (
        _ev_safety_stop_attempt_limit_reached(
            [{**failed_stop, "attempted_at": now - timedelta(days=2)}] * 3,
            now,
        )
        is False
    )
    assert _ev_safety_stop_attempt_limit_reached("invalid", now) is False
    assert _ev_safety_stop_attempt_limit_reached("invalid", now, additional_failures=3) is True
    assert _ev_safety_stop_attempt_limit_reached(
        [{**failed_stop, "attempted_at": now.replace(tzinfo=None).isoformat()}] * 3,
        now,
    )
    assert (
        _ev_safety_stop_attempt_limit_reached(
            [{**failed_stop, "attempted_at": "invalid"}] * 3,
            now,
        )
        is False
    )
    assert _ev_safety_stop_attempt_limit_reached(["invalid", {"asset": "climate"}], now) is False
    from custom_components.ha_energy_planner.safety import ev_stop_failure_paused

    assert ev_stop_failure_paused(None, now) is False
    assert ev_stop_failure_paused({"reason": "ev_stop_not_confirmed"}, now) is False
    assert ev_stop_failure_paused({"reason": "ev_stop_not_confirmed", "safety_stop_failure": True}, now) is True


def test_failed_ev_safety_stop_backoff_survives_unrelated_pause_overwrite() -> None:
    now = datetime.now(UTC)
    failed_stop = {
        "asset": "ev",
        "kind": "ev_stop",
        "result": "failed",
        "attempted_at": now - timedelta(minutes=5),
        "desired_state": {"ev_safety_stop": True},
    }
    store = FakeStore()
    store.data["execution_audit"] = [failed_stop]
    store.data["ownership"] = {"ev_smart_charging_state": {"switch.ev": "on"}}
    store.data["control_pause"] = {
        "active": True,
        "assets": ["climate"],
        "until": now + timedelta(minutes=2),
        "reason": "hvac_state_confirmation_failed",
    }
    executor = Executor(store, options={CONF_EV_CONTROL_ENABLED: True})
    action = SimpleNamespace(
        asset=ActionAsset.EV,
        kind=ActionKind.EV_STOP,
        desired_state={"ev_safety_stop": True},
    )

    assert _ev_safety_stop_backoff_active([failed_stop], now) is True
    assert executor._control_rejection_reason(action, now) == "ev_control_paused"
    context = SimpleNamespace(
        active_overrides=[],
        ev_connected=False,
        input_health=InputHealth.HEALTHY,
        slots=[],
    )
    assert executor._owned_ev_safety_stop(SimpleNamespace(created_at=now), context) is None
    assert (
        _ev_safety_stop_backoff_active(
            [{**failed_stop, "attempted_at": now - timedelta(minutes=11)}],
            now,
        )
        is False
    )
    assert _ev_safety_stop_backoff_active("invalid", now) is False
    assert (
        _ev_safety_stop_backoff_active(
            ["invalid", {**failed_stop, "attempted_at": "invalid"}],
            now,
        )
        is False
    )


def test_persisted_ev_safety_stop_block_survives_audit_rotation() -> None:
    now = datetime.now(UTC)
    limits = {"ev_safety_stop_blocked_until": now + timedelta(hours=23)}

    assert _ev_safety_stop_block_active(limits, now) is True
    assert (
        _ev_safety_stop_block_active(
            {"ev_safety_stop_blocked_until": now - timedelta(seconds=1)},
            now,
        )
        is False
    )
    assert (
        _ev_safety_stop_block_active(
            {"ev_safety_stop_blocked_until": "invalid"},
            now,
        )
        is False
    )
    assert _ev_safety_stop_block_active(None, now) is False


def test_owned_ev_safety_stop_is_rejected_after_retry_limit() -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    store.data["execution_audit"] = [
        {
            "asset": "ev",
            "kind": "ev_stop",
            "result": "failed",
            "attempted_at": now,
            "desired_state": {"ev_safety_stop": True},
        }
    ] * 3
    executor = Executor(store, options={CONF_EV_CONTROL_ENABLED: True})
    action = SimpleNamespace(
        asset=ActionAsset.EV,
        kind=ActionKind.EV_STOP,
        desired_state={"ev_safety_stop": True},
    )

    assert executor._control_rejection_reason(action, now) == "ev_safety_stop_retry_limit_reached"
    assert executor._owned_ev_safety_stop(SimpleNamespace(created_at=now), None) is None


def test_failed_start_pause_does_not_block_owned_ev_safety_stop() -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    store.data["control_pause"] = {
        "active": True,
        "assets": ["ev"],
        "until": now + timedelta(minutes=10),
        "reason": "ev_charging_confirmation_timeout",
    }
    executor = Executor(store, options={CONF_EV_CONTROL_ENABLED: True})
    action = SimpleNamespace(
        asset=ActionAsset.EV,
        kind=ActionKind.EV_STOP,
        desired_state={"ev_safety_stop": True},
    )

    assert executor._control_rejection_reason(action, now) is None

    store.data["control_pause"]["safety_stop_failure"] = True
    assert executor._control_rejection_reason(action, now) == "ev_control_paused"


class FakeStore:
    """Minimal planner store."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {"ownership": {}, "outcomes": []}
        self.flush_count = 0

    async def async_add_outcome(self, outcome: Any) -> None:
        self.data["outcomes"].append(outcome)

    def record_ev_start_dispatch(self, outcome: ActionOutcome) -> None:
        self.data.setdefault("ev_start_dispatches", []).append(outcome)

    async def async_save_restore_notification_failures(self, failures: dict[str, Any]) -> None:
        self.data["restore_notification_failures"] = failures

    async def async_save_ev_telemetry(self, telemetry: dict[str, Any]) -> None:
        self.data["ev_telemetry"] = telemetry

    async def async_save_hvac_cycle(self, cycle: dict[str, Any]) -> None:
        self.data["hvac_cycle"] = cycle

    async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
        self.data["ownership"] = ownership

    async def async_publish_ev_release(self, stage, is_current) -> bool:
        if not is_current():
            return False
        self.data.update(stage())
        return True

    async def async_save_command_rate_limits(self, limits: dict[str, Any]) -> None:
        self.data["command_rate_limits"] = limits

    async def async_reanchor_export_attempts(self, now):
        from custom_components.ha_energy_planner.action_limits import budget_history, reanchor_export_attempts

        self.data["action_attempts"] = reanchor_export_attempts(budget_history(self.data), now)

    async def async_save_control_pause(self, pause: dict[str, Any]) -> None:
        self.data["control_pause"] = pause

    async def async_clear_ownership(self) -> None:
        self.data["ownership"] = {}

    async def async_flush(self) -> None:
        self.flush_count += 1

    @asynccontextmanager
    async def async_delay_save(self):
        yield


def _arm_store(store: FakeStore, executor: Executor) -> None:
    """Install a complete production contract for active execution tests."""
    store.data["production"] = {
        "armed": True,
        "dry_run_ready_cycles": 3,
        "dry_run_evidence_fingerprint": production_evidence_fingerprint(executor.entry_data, executor.options),
    }


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] | None = None


class FakeStates:
    """Minimal state registry."""

    def __init__(self, values: dict[str, str | FakeState] | None = None) -> None:
        self.values = values or {}

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        if isinstance(value, FakeState):
            return value
        attributes = {"temperature": 21.0} if entity_id.startswith("climate.") else None
        if entity_id.startswith(("select.enphase", "input_select.enphase")):
            attributes = {
                "options": [
                    "AI Optimisation",
                    "Self-Consumption",
                    "Full Backup",
                    "Savings",
                    "Self Consumption",
                    "Custom Baseline",
                ]
            }
        return FakeState(value, attributes)


class FakeServices:
    """Minimal service registry."""

    def __init__(self, states: FakeStates) -> None:
        self.states = states
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def has_service(self, domain: str, service: str) -> bool:
        return True

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
        *,
        context: Context | None = None,
    ) -> None:
        self.calls.append((domain, service, data))
        entity_id = data.get("entity_id")
        if entity_id and service == "turn_on":
            self.states.values[entity_id] = "on"
        elif entity_id and service == "turn_off":
            self.states.values[entity_id] = "off"
        elif entity_id and service == "select_option" and "option" in data:
            self.states.values[entity_id] = str(data["option"])


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, str | FakeState] | None = None) -> None:
        self.states = FakeStates(values)
        self.services = FakeServices(self.states)

    def async_create_task(self, coroutine: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        return asyncio.create_task(coroutine, name=name)


def _without_ev_restore_dismissals(hass: FakeHass) -> list[tuple[str, str, dict[str, Any]]]:
    """Keep dispatch assertions independent of recovered-alert cleanup."""
    return [
        call
        for call in hass.services.calls
        if not (
            call[:2] == ("persistent_notification", "dismiss")
            and call[2]["notification_id"].startswith("ha_energy_planner_restore_safe_state_ev")
        )
    ]


def _context(now: datetime) -> DecisionContext:
    return DecisionContext(
        created_at=now,
        plan_id="plan-1",
        slots=[DecisionSlot(now, 0.1, 0.05, 0, 1)],
        current_battery_soc_percent=50,
        current_ev_soc_percent=40,
        occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY,
    )


def test_executor_loads_hvac_takeover_timestamp_from_store() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    store = FakeStore()
    store.data["ownership"]["planner_takeover_started_at"] = now.isoformat()
    store.data["ownership"]["hvac_control"] = {"phase": "away_off"}

    ownership = Executor(store)._ownership_from_store()

    assert ownership.planner_takeover_started_at == now
    assert ownership.hvac_control_phase == "away_off"


def test_executor_ignores_malformed_ownership_timestamps_from_store() -> None:
    store = FakeStore()
    store.data["ownership"] = {
        "enphase_profile_changed_at": "not-a-date",
        "planner_takeover_started_at": "also-not-a-date",
        "manual_hvac_override_expires_at": "still-not-a-date",
        "hvac_control": "not-a-mapping",
    }

    ownership = Executor(store)._ownership_from_store()

    assert ownership.enphase_profile_changed_at is None
    assert ownership.planner_takeover_started_at is None
    assert ownership.manual_hvac_override_expires_at is None
    assert ownership.hvac_control_phase is None


def test_executor_rejects_ev_action_when_discovery_fails() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(
        store,
        hass=hass,
        entry_data={"ev_charger_entity": "switch.ev_start"},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
        },
    )
    _arm_store(store, executor)
    asyncio.run(executor.async_evaluate(plan, _context(now)))
    assert store.data["outcomes"][0].result == "rejected"
    assert store.data["outcomes"][0].reason == "ev_start_control_unavailable,ev_stop_control_unavailable"
    assert hass.services.calls == []


def test_executor_keep_on_ignores_unavailable_separate_start_control() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev-keep-on",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"keep_charger_on": True},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_control": "off",
            "button.ev_start": "unavailable",
        }
    )
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.ev_control"}),
        ("persistent_notification", "dismiss", {"notification_id": "ha_energy_planner_ev_interrupted"}),
    ]
    assert store.data["outcomes"][0].result == "applied"
    assert store.data["outcomes"][0].reason == ("ev_charger_enabled_for_preconditioning")


def test_executor_keep_on_rejects_invalid_persistent_controls() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev-keep-on",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"keep_charger_on": True},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    cases = [
        (
            {
                CONF_EV_CONNECTED: "binary_sensor.ev_connected",
                "ev_charger_start_entity": "input_boolean.ev_start",
            },
            {
                "binary_sensor.ev_connected": "on",
                "input_boolean.ev_start": "off",
                "input_boolean.ev_stop": "on",
            },
            "ev_stop_control_not_configured,ev_keep_on_requires_stateful_control",
        ),
        (
            {
                CONF_EV_CONNECTED: "binary_sensor.ev_connected",
                CONF_EV_CHARGER: "switch.missing_control",
            },
            {
                "binary_sensor.ev_connected": "on",
                "input_boolean.ev_start": "off",
                "input_boolean.ev_stop": "on",
            },
            "ev_stop_control_unavailable,ev_keep_on_control_unavailable",
        ),
    ]

    for entry_data, states, expected_reason in cases:
        store = FakeStore()
        hass = FakeHass(states)
        executor = Executor(
            store,
            hass=hass,
            entry_data=entry_data,
            options={
                **DEFAULT_OPTIONS,
                "planner_enabled": True,
                "dry_run": False,
                CONF_EV_CONTROL_ENABLED: True,
            },
        )
        _arm_store(store, executor)

        asyncio.run(executor.async_evaluate(plan, _context(now)))

        assert hass.services.calls == []
        assert store.data["outcomes"][0].result == "rejected"
        assert store.data["outcomes"][0].reason == expected_reason


def test_successful_restore_safe_state_dismisses_old_alert_without_notifying() -> None:
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(
        store,
        hass=hass,
        options={CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED: False},
    )

    outcome = asyncio.run(executor.async_restore_safe_state("test_restore_reason"))

    assert outcome.result == "restored"
    assert store.data["ownership"] == {}
    assert hass.services.calls == [
        ("persistent_notification", "dismiss", {"notification_id": f"ha_energy_planner_restore_safe_state{suffix}"})
        for suffix in ("_daikin", "_enphase", "_enphase_export_limit", "_ev", "")
    ]


def test_failed_restore_notification_is_actionable_and_deduplicated() -> None:
    hass = FakeHass()
    executor = Executor(FakeStore(), hass=hass)
    outcome = SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_restore_failed")

    asyncio.run(executor._async_notify_restore(outcome))
    asyncio.run(executor._async_notify_restore(outcome))

    assert hass.services.calls == [
        (
            "persistent_notification",
            "create",
            {
                "title": "Energy Planner safe-state restore failed",
                "message": (
                    "Some planner-owned controls could not be restored. Check the mapped devices and retry. "
                    "Reason: hvac_restore_failed."
                ),
                "notification_id": "ha_energy_planner_restore_safe_state",
            },
        )
    ]


def _capture_startup_callbacks(hass: FakeHass, monkeypatch: Any) -> list[Any]:
    hass.state = CoreState.starting
    hass.data = {}
    started = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.notifications.async_at_started",
        lambda hass, callback: started.append(callback) or (lambda: None),
    )
    return started


@pytest.mark.parametrize("scope", [None, "enphase"])
def test_failed_restore_notification_waits_for_home_assistant_startup(
    monkeypatch: object,
    scope: str | None,
) -> None:
    hass = FakeHass()
    start_callbacks = _capture_startup_callbacks(hass, monkeypatch)
    executor = Executor(FakeStore(), hass=hass)
    outcome = SimpleNamespace(result=OutcomeResult.FAILED, reason="enphase_profile_entity_unavailable")
    asyncio.run(executor._async_notify_restore(outcome, scope=scope))

    assert hass.services.calls == []
    assert len(start_callbacks) == 1
    assert executor._plan_fallback_notification_signatures == {}

    hass.state = CoreState.running
    asyncio.run(start_callbacks[0](hass))

    assert len(hass.services.calls) == 1
    assert hass.services.calls[0][0:2] == ("persistent_notification", "create")
    restore_id = "ha_energy_planner_restore_safe_state" + (f"_{scope}" if scope else "")
    assert hass.services.calls[0][2]["notification_id"] == restore_id
    assert outcome.reason in hass.services.calls[0][2]["message"]
    assert restore_id in executor._plan_fallback_notification_signatures


def test_recovered_restore_cancels_deferred_startup_notification(monkeypatch: object) -> None:
    hass = FakeHass()
    hass.data = {}
    hass.state = CoreState.starting
    executor = Executor(FakeStore(), hass=hass)
    start_callbacks: list[Any] = []
    listener_cancelled: list[bool] = []
    monkeypatch.setattr(
        notifications_module,
        "async_at_started",
        lambda hass_arg, callback: (start_callbacks.append(callback) or (lambda: listener_cancelled.append(True))),
    )

    asyncio.run(
        executor._async_notify_restore(
            SimpleNamespace(result=OutcomeResult.FAILED, reason="enphase_profile_entity_unavailable")
        )
    )
    asyncio.run(
        executor._async_notify_restore(SimpleNamespace(result=OutcomeResult.RESTORED, reason="enphase_profile_applied"))
    )

    assert listener_cancelled == [True]
    hass.state = CoreState.running
    asyncio.run(start_callbacks[0](hass))
    assert all(call[1] != "create" for call in hass.services.calls)


@pytest.mark.parametrize("profile_control", [False, True, None])
@pytest.mark.parametrize("reason", ["manual", "configuration_changed", "startup_auto_recovery", "entry_unload"])
def test_restore_safe_state_respects_unowned_enphase_control(profile_control: bool | None, reason: str) -> None:
    store = FakeStore()
    hass = FakeHass({"select.enphase": "Self Consumption"})
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_ENPHASE_PROFILE: "select.enphase",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
        options={} if profile_control is None else {CONF_ENPHASE_CONTROL_ENABLED: profile_control},
    )

    outcome = asyncio.run(executor.async_restore_safe_state(reason))

    assert outcome.result == "restored"
    assert outcome.reason == (f"{reason}:enphase_profile_applied" if profile_control else reason)
    assert outcome.post_state["ownership"] == "cleared"
    assert hass.states.values["select.enphase"] == ("AI Optimisation" if profile_control else "Self Consumption")
    profile_calls = [call for call in hass.services.calls if call[0] == "select"]
    assert profile_calls == (
        [
            (
                "select",
                "select_option",
                {"entity_id": "select.enphase", "option": "AI Optimisation"},
            )
        ]
        if profile_control
        else []
    )


@pytest.mark.parametrize("available", [False, True])
def test_disabled_profile_control_still_restores_owned_baseline(available: bool) -> None:
    store = FakeStore()
    baseline = {"enphase_profile": "Custom Baseline"}
    store.data["ownership"] = dict(baseline)
    hass = FakeHass({"select.enphase": "Full Backup"} if available else {})
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_ENPHASE_PROFILE: "select.enphase", CONF_ENPHASE_AI_PROFILE: "AI Optimisation"},
        options={CONF_ENPHASE_CONTROL_ENABLED: False},
    )

    outcome = asyncio.run(executor.async_restore_safe_state("startup_auto_recovery"))

    assert outcome.result == (OutcomeResult.RESTORED if available else OutcomeResult.FAILED)
    assert store.data["ownership"] == ({} if available else baseline)
    if available:
        assert hass.states.values["select.enphase"] == "Custom Baseline"
    else:
        assert "enphase_profile_entity_unavailable" in outcome.reason


@pytest.mark.parametrize(
    "restore_reason",
    ["production_evidence_contract_changed", "startup_auto_recovery", "startup_control_paused"],
)
@pytest.mark.parametrize(
    ("profile_options", "fallback_reason"),
    [
        (None, "enphase_profile_entity_unavailable"),
        (["Self Consumption", "AI Optimisation"], "enphase_profile_roles_invalid"),
        (["Self Consumption", "Full Backup"], "enphase_profile_no_longer_offered"),
    ],
)
def test_restore_safe_state_ignores_unavailable_unowned_enphase_fallback(
    restore_reason: str,
    profile_options: list[str] | None,
    fallback_reason: str,
) -> None:
    store = FakeStore()
    hass = FakeHass(
        {
            "select.enphase": FakeState("Self Consumption", {"options": profile_options}),
        }
        if profile_options is not None
        else {}
    )
    executor = Executor(
        store,
        hass=hass,
        options={CONF_ENPHASE_CONTROL_ENABLED: True},
        entry_data={
            CONF_ENPHASE_PROFILE: "select.enphase",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    )

    outcome = asyncio.run(executor.async_restore_safe_state(restore_reason))

    assert outcome.result == OutcomeResult.RESTORED
    assert outcome.reason == f"{restore_reason}:{fallback_reason}"
    assert store.data["ownership"] == {}
    assert all(call[1] not in {"create", "select_option"} for call in hass.services.calls)


def test_restore_safe_state_fails_for_unavailable_owned_enphase_profile() -> None:
    store = FakeStore()
    store.data["ownership"] = {"enphase_profile": "Self Consumption"}
    hass = FakeHass()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_ENPHASE_PROFILE: "select.enphase",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
    )

    outcome = asyncio.run(executor.async_restore_safe_state("startup"))

    assert outcome.result == OutcomeResult.FAILED
    assert outcome.reason == "startup:enphase_profile_entity_unavailable"
    assert store.data["ownership"] == {"enphase_profile": "Self Consumption"}
    assert any(call[1] == "create" for call in hass.services.calls)


def test_manual_restore_fails_for_unowned_enphase_fallback_failure(
    monkeypatch: object,
) -> None:
    class FailedEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore_ai(self) -> object:
            return SimpleNamespace(
                applied=False,
                reason="enphase_profile_service_failed",
                pre_state={},
                post_state={},
            )

    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", FailedEnphaseAdapter)
    hass = FakeHass()

    executor = Executor(FakeStore(), hass=hass, options={CONF_ENPHASE_CONTROL_ENABLED: True})
    outcome = asyncio.run(executor.async_restore_safe_state("manual_service_call"))

    assert outcome.result == OutcomeResult.FAILED
    assert outcome.reason == "manual_service_call:enphase_profile_service_failed"
    assert any(call[1] == "create" for call in hass.services.calls)


def test_unowned_enphase_fallback_exception_remains_a_restore_failure(
    monkeypatch: object,
) -> None:
    class RaisingEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore_ai(self) -> object:
            raise RuntimeError("service failure")

    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", RaisingEnphaseAdapter)

    executor = Executor(FakeStore(), hass=FakeHass(), options={CONF_ENPHASE_CONTROL_ENABLED: True})
    outcome = asyncio.run(executor.async_restore_safe_state("manual_service_call"))

    assert outcome.result == OutcomeResult.FAILED
    assert outcome.reason == "manual_service_call:enphase_restore_exception"


def test_infeasible_ev_schedule_creates_persistent_notification_before_rejection() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={"target_soc_percent": 65, "ready_by": "07:00", "infeasible": True},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(
        store,
        hass=hass,
        entry_data={"ev_charger_entity": "switch.ev_start"},
        options={**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False, CONF_EV_CONTROL_ENABLED: True},
    )

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert hass.services.calls == [
        (
            "persistent_notification",
            "create",
            {
                "title": "Energy Planner EV target infeasible",
                "message": (
                    "The EV cannot reach the requested ready-by target with the current schedule. "
                    "Planned target: 65%. Ready by: 07:00."
                ),
                "notification_id": "ha_energy_planner_ev_infeasible",
            },
        )
    ]
    assert store.data["outcomes"][0].result == "rejected"
    asyncio.run(executor._async_notify_ev_infeasible(action))
    assert len(hass.services.calls) == 1
    plan.actions = []
    asyncio.run(executor.async_notify_plan_fallback(plan, []))
    assert hass.services.calls[-1] == (
        "persistent_notification",
        "dismiss",
        {"notification_id": "ha_energy_planner_ev_infeasible"},
    )


def test_notification_ids_and_titles_are_isolated_per_config_entry() -> None:
    garage = Executor(FakeStore(), entry_id="entry-garage", entry_title="Garage EV")
    driveway = Executor(FakeStore(), entry_id="entry-driveway", entry_title="Driveway EV")

    garage_ids = set(garage._plan_fallback_notification_ids())
    driveway_ids = set(driveway._plan_fallback_notification_ids())

    assert garage_ids.isdisjoint(driveway_ids)
    assert garage._notification_id("ha_energy_planner_restore_safe_state") == (
        "ha_energy_planner_restore_safe_state_entry-garage"
    )
    assert driveway._notification_title("plan unsafe") == "Driveway EV: plan unsafe"


def test_plan_fallback_notification_reports_unsafe_and_grid_limit_classes() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["daikin_climate_unavailable", "grid_import_limit_exceeded"],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(store, hass=hass)

    asyncio.run(
        executor.async_notify_plan_fallback(
            plan,
            ["input_health_unsafe", "grid_import_limit_exceeded"],
        )
    )

    assert hass.services.calls == [
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_hvac_capability"},
        ),
        (
            "persistent_notification",
            "create",
            {
                "title": "Energy Planner configuration needs attention",
                "message": (
                    "Automatic control is blocked because required configuration or mapped entities "
                    "need attention. Reason codes: daikin_climate_unavailable."
                ),
                "notification_id": "ha_energy_planner_plan_unsafe",
            },
        ),
        (
            "persistent_notification",
            "create",
            {
                "title": "Energy Planner grid limit fallback",
                "message": (
                    "The current plan would exceed a configured grid import/export hard limit. "
                    "Reason codes: grid_import_limit_exceeded."
                ),
                "notification_id": "ha_energy_planner_grid_limit_fallback",
            },
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_haeo_fallback"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_ev_infeasible"},
        ),
    ]


def test_plan_fallback_notification_dismisses_during_startup_grace() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["input_health_unsafe", "daikin_climate_unavailable"],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(store, hass=hass, notification_grace_until=now + timedelta(minutes=5))

    asyncio.run(executor.async_notify_plan_fallback(plan, ["input_health_unsafe"]))

    assert hass.services.calls == [
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_plan_unsafe"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_grid_limit_fallback"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_ev_infeasible"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_hvac_capability"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_haeo_fallback"},
        ),
    ]


def test_hvac_capability_notification_is_deduplicated_and_recovers() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.DEGRADED,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=0.8,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["main_climate_target_unavailable"],
    )
    hass = FakeHass({"climate.daikin": FakeState("off", {})})
    executor = Executor(
        FakeStore(),
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )

    asyncio.run(executor.async_notify_plan_fallback(plan, []))
    asyncio.run(executor.async_notify_plan_fallback(plan, []))

    creates = [
        call
        for call in hass.services.calls
        if call[:2] == ("persistent_notification", "create")
        and call[2]["notification_id"] == "ha_energy_planner_hvac_capability"
    ]
    assert len(creates) == 1
    assert "Restore the thermostat target." in creates[0][2]["message"]

    plan.input_issues = []
    asyncio.run(executor.async_notify_plan_fallback(plan, []))
    assert (
        "persistent_notification",
        "dismiss",
        {"notification_id": "ha_energy_planner_hvac_capability"},
    ) in hass.services.calls


def test_stale_cool_fault_does_not_notify_after_switching_to_dry(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone = "climate.daikin", "climate.bedroom"
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    hass = FakeHass({head: FakeState("dry", {"temperature": 21}), zone: FakeState("dry", {"zone_id": 0})})
    executor = Executor(
        FakeStore(),
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    plan = EnergyPlan(
        "stale-cool-plan",
        datetime.now(UTC),
        24,
        5,
        "unsafe",
        InputHealth.UNSAFE,
        PlannerMode.ACTIVE_DEGRADED,
        "test",
        0.0,
        None,
        [],
        [],
        input_issues=["climate_zone_target_unavailable"],
    )

    asyncio.run(executor.async_notify_plan_fallback(plan, ["input_health_unsafe"]))

    assert not any(
        domain == "persistent_notification" and service == "create" for domain, service, _ in hass.services.calls
    )
    assert (
        "persistent_notification",
        "dismiss",
        {"notification_id": "ha_energy_planner_hvac_capability"},
    ) in hass.services.calls


@pytest.mark.parametrize("recover_to_cool", [False, True], ids=["off", "cool"])
@pytest.mark.parametrize("independent_zones", [False, True])
def test_daikin_dry_mode_replay(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    recover_to_cool: bool,
    independent_zones: bool,
) -> None:
    fixture = json.loads((Path(__file__).parent / "fixtures/hvac/daikin_dry_mode.json").read_text())
    ids = fixture["entity_ids"]
    zones = [ids["main"], ids["bedrooms"]]
    export_entity = "sensor.enphase_export_limit"
    daikin = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = {
        **dict.fromkeys(ids.values(), daikin),
        export_entity: SimpleNamespace(
            platform="enphase_ev",
            domain="sensor",
            config_entry_id="enphase",
            unique_id="site_export_limit",
            device_id="gateway",
        ),
    }
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))

    class UnexpectedAdapter(_HVACAdapterDouble):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("takeover must be rejected before constructing the adapter")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", UnexpectedAdapter)
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    action = PlanAction(
        "queued-hvac",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "cool", "target_temperature": 21},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    hass = FakeHass(
        {
            "switch.ev": "off",
            export_entity: FakeState(
                "disabled",
                {"last_successful_readback": now.timestamp(), "slew_rate": 1, "pending": False},
            ),
        }
    )
    entry_data = {
        CONF_DAIKIN_CLIMATE: ids["head"],
        CONF_CLIMATE_ZONES: zones,
        CONF_EV_CHARGER: "switch.ev",
        CONF_ENPHASE_EXPORT_LIMIT_ENTITY: export_entity,
    }
    options = {
        CONF_CLIMATE_CONTROL_ENABLED: True,
        CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: not independent_zones,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True,
    }
    if independent_zones:
        switches = ["switch.daikin_main", "switch.daikin_bedrooms"]
        entry_data[CONF_CLIMATE_ZONES] = [*zones, *switches]
        entry_data["hvac_zone_control"] = {
            "pairs": dict(zip(switches, zones, strict=True)),
            "safe_open_sets": [switches],
        }
        hass.states.values.update(dict.fromkeys(switches, "on"))
        registry.update(dict.fromkeys(switches, daikin))
    store = FakeStore()
    executor = Executor(store, hass=hass, entry_data=entry_data, options=options)
    _arm_store(store, executor)
    log_state = SimpleNamespace(entry_data=entry_data)
    executor.log_dry_takeover_transition = partial(EnergyPlannerCoordinator._log_dry_takeover_transition, log_state)
    caplog.set_level(logging.INFO)

    def notification_calls(service: str) -> list[dict[str, Any]]:
        return [
            data
            for domain, action, data in hass.services.calls
            if (domain, action) == ("persistent_notification", service)
            and data["notification_id"] == "ha_energy_planner_hvac_capability"
        ]

    async def refresh(sample: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        for role, entity in ids.items():
            hass.states.values[entity] = FakeState(sample["mode"], sample[f"{role}_attributes"])
        areas, discovery = _runtime_control_area_report(
            hass,
            entry_data,
            options,
            plan=plan,
            pause={},
            now=now,
            export_ownership={},
        )
        hvac = discovery["hvac"]
        executor.log_dry_takeover_transition(HVAC_DRY_ZONE_TARGETS_ABSENT in hvac["issues"])
        EnergyPlannerCoordinator._log_availability_transition(log_state, hvac["issues"], hvac_details=hvac["details"])
        await executor.async_notify_plan_fallback(replace(plan, input_issues=hvac["issues"]), [])
        return areas, hvac

    async def run() -> None:
        off, dry, back_off = fixture["samples"]
        areas, _ = await refresh(off)
        assert areas["ready"] == ["ev", "hvac", "enphase_export_limit"]
        hass.services.calls.clear()
        for _ in range(2):
            areas, hvac = await refresh(dry)
            assert areas["ready"] == ["ev", "enphase_export_limit"]
            assert areas["blocked"] == ["hvac"]
            assert hvac["issues"] == [HVAC_DRY_ZONE_TARGETS_ABSENT]
            assert hvac["details"]["zone_targets_absent_in_dry_mode"] == zones
            assert hvac["details"]["zone_targets_unavailable"] == []
        assert notification_calls("create") == []
        assert not [record for record in caplog.records if record.levelno >= logging.WARNING]
        assert await executor.async_evaluate(plan) is None
        assert store.data["outcomes"][-1].result == OutcomeResult.REJECTED
        assert store.data["outcomes"][-1].reason == HVAC_DRY_ZONE_TARGETS_ABSENT
        assert store.data["outcomes"][-1].command_sent is False
        assert store.data["outcomes"][-1].capability_issues == [HVAC_DRY_ZONE_TARGETS_ABSENT]
        assert store.data["ownership"] == {}
        assert all(domain == "persistent_notification" for domain, _, _ in hass.services.calls)

        if not recover_to_cool:
            monkeypatch.setattr(executor_module, "DaikinHVACAdapter", DaikinHVACAdapter)
            automation = "automation.hvac_schedule"
            hass.states.values[automation] = FakeState("off", {})
            store.data["ownership"] = {"climate_automations": {automation: "on"}}
            release = replace(
                action,
                kind=ActionKind.RELEASE_HVAC,
                desired_state={"release_reason": "hvac_required_evidence_lost"},
            )
            released = await executor.async_evaluate(
                replace(
                    plan,
                    actions=[action, release],
                    input_issues=[HVAC_DRY_ZONE_TARGETS_ABSENT],
                )
            )
            assert released is release
            assert store.data["outcomes"][-1].result == OutcomeResult.RESTORED
            assert store.data["ownership"] == {}
            assert hass.states.get(automation).state == "on"
            assert hass.states.get(ids["head"]).state == "dry"
            assert [call for call in hass.services.calls if call[0] != "persistent_notification"] == [
                ("automation", "turn_on", {"entity_id": automation}),
            ]
            hass.services.calls.clear()

        if recover_to_cool:
            cool_unreadable = {**dry, "mode": "cool", "main_attributes": {"zone_id": 0, "temperature": 21}}
            for _ in range(2):
                areas, hvac = await refresh(cool_unreadable)
                assert areas["blocked"] == ["hvac"]
                assert hvac["issues"] == ["climate_zone_target_unavailable"]
                assert hvac["details"]["zone_targets_absent_in_dry_mode"] == []
            assert len(notification_calls("create")) == 1
            assert zones[1] in notification_calls("create")[0]["message"]
            assert zones[0] not in notification_calls("create")[0]["message"]
            hass.services.calls.clear()
            back_off = {
                **cool_unreadable,
                "main_attributes": {"zone_id": 0, "temperature": 21},
                "bedrooms_attributes": {"zone_id": 1, "temperature": 21},
            }

        areas, hvac = await refresh(back_off)
        await refresh(back_off)
        assert areas["ready"] == ["ev", "hvac", "enphase_export_limit"]
        assert hvac["issues"] == []
        assert hvac["details"]["zone_targets_absent_in_dry_mode"] == []
        assert notification_calls("create") == []
        assert notification_calls("dismiss")
        assert all(domain == "persistent_notification" for domain, _, _ in hass.services.calls)

    asyncio.run(run())
    coordinator_logs = [r for r in caplog.records if r.name.endswith(".coordinator")]
    assert [(r.message, r.levelno) for r in coordinator_logs[:2]] == [
        (HVAC_DRY_TAKEOVER_SUMMARY, logging.INFO),
        ("Daikin Dry mode no longer blocks HVAC takeover", logging.INFO),
    ]
    if recover_to_cool:
        warning, recovered = coordinator_logs[2:]
        assert warning.levelno == logging.WARNING
        assert warning.message.endswith(
            f"required_evidence_missing issue=climate_zone_target_unavailable entities={zones[1]}"
        )
        assert recovered.levelno == logging.INFO
        assert "required_evidence_restored issue=climate_zone_target_unavailable" in recovered.message
    else:
        assert len(coordinator_logs) == 2


@pytest.mark.parametrize("dry_during_reconciliation", [False, True])
@pytest.mark.parametrize("action_requests_sync", [False, True])
def test_queued_dry_takeover_is_reported_before_minimum_cycle_rejection(
    monkeypatch: pytest.MonkeyPatch,
    dry_during_reconciliation: bool,
    action_requests_sync: bool,
) -> None:
    head, zone = "climate.daikin", "climate.daikin_bedroom"
    hass = FakeHass(
        {
            head: FakeState("cool", {"temperature": 21}),
            zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        }
    )
    daikin = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), daikin)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    store = FakeStore()
    store.data["hvac_cycle"] = {"entity_id": head, "changed_at": now.isoformat(), "mode": "cool"}
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: not action_requests_sync,
        },
    )
    _arm_store(store, executor)

    def enter_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    if dry_during_reconciliation:

        async def reconcile() -> None:
            enter_dry()

        monkeypatch.setattr(executor, "async_reconcile_hvac_cycle", reconcile)
    else:
        enter_dry()

    transitions: list[bool] = []
    executor.log_dry_takeover_transition = transitions.append
    action = PlanAction(
        "queued-cool",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "cool", "target_temperature": 20, "configured_zones_only": action_requests_sync},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    assert asyncio.run(executor.async_evaluate(plan)) is None
    assert store.data["outcomes"][-1].reason == HVAC_DRY_ZONE_TARGETS_ABSENT
    assert store.data["outcomes"][-1].capability_issues == [HVAC_DRY_ZONE_TARGETS_ABSENT]
    assert store.data["outcomes"][-1].command_sent is False
    assert transitions == ([False, True] if dry_during_reconciliation else [True])
    assert not hass.services.calls


@pytest.mark.parametrize(
    "head_mode,confirmed,missing_target,recovery_failed",
    [
        ("cool", True, False, False),
        ("cool", True, True, False),
        ("cool", False, False, False),
        ("dry", True, False, False),
        ("cool", True, False, True),
    ],
)
def test_queued_dry_release_rechecks_a_provisional_off_start(
    monkeypatch: pytest.MonkeyPatch,
    head_mode: str,
    confirmed: bool,
    missing_target: bool,
    recovery_failed: bool,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    zone_attrs = {"zone_id": 0}
    if not missing_target and head_mode == "cool":
        zone_attrs["temperature"] = 21
    hass = FakeHass({head: FakeState(head_mode, {"temperature": 21}), zone: FakeState(head_mode, zone_attrs)})
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": {"main_state_committed": confirmed, "main_state": {"hvac_mode": "off"}}}
    if recovery_failed:
        store.data["ownership"]["hvac_control"]["required_evidence_lost"] = "hvac_release_failed"
    executor = Executor(store, hass=hass, entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]})
    action = PlanAction(
        "queued-hvac-release",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.RELEASE_HVAC,
        {"release_reason": "hvac_required_evidence_lost", HVAC_DRY_RELEASE_DURING_OFF_START: True},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    assert asyncio.run(executor.async_evaluate(plan)) is action
    if confirmed and head_mode == "cool" and not missing_target and not recovery_failed:
        assert store.data["outcomes"][-1].reason == "hvac_off_start_confirmed"
        assert store.data["ownership"]["hvac_control"]["main_state_committed"] is True
        assert not hass.services.calls
    else:
        assert store.data["outcomes"][-1].result == OutcomeResult.RESTORED
        assert store.data["ownership"] == {}
        assert ("climate", "turn_off", {"entity_id": head}) in hass.services.calls


def test_pending_automation_recovery_runs_before_a_queued_takeover(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.hvac_schedule"
    hass = FakeHass(
        {
            head: FakeState("cool", {"temperature": 21}),
            zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
            automation: FakeState("on", {"current": 0}),
        }
    )
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {automation: "on"},
        "hvac_control": {
            HVAC_PENDING_AUTOMATION_OFF: automation,
            "required_evidence_lost": "hvac_acquisition_rollback_failed",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation]},
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    _arm_store(store, executor)
    action = PlanAction(
        "queued-away-off",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"phase": "away_off", "hvac_mode": "off"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    assert asyncio.run(executor.async_evaluate(plan)) is None
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.RESTORED
    assert [call for call in hass.services.calls if call[0] != "persistent_notification"] == [
        ("automation", "turn_on", {"entity_id": automation}),
    ]


@pytest.mark.parametrize("interruption", ["timeout", "recovery_cancelled", "dispatch_cancelled", "manual_timeout"])
def test_release_recovers_unconfirmed_suppression_with_cached_on(
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.hvac_schedule"
    hass = FakeHass(
        {
            head: FakeState("cool", {"temperature": 21}),
            zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
            automation: FakeState("on", {"current": 0}),
        }
    )
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    store = FakeStore()
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation]}
    options = {CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}
    executor = Executor(store, hass=hass, entry_data=entry_data, options=options)
    _arm_store(store, executor)
    action = PlanAction(
        "queued-away-off",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"phase": "away_off", "hvac_mode": "off"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    enabled = True
    first_restore = True
    dispatch = hass.services.async_call
    confirm = DaikinHVACAdapter._async_confirm_state

    async def dispatch_with_pending_stop(domain, service, data, **kwargs):
        nonlocal enabled, first_restore
        if (domain, service) == ("automation", "turn_off"):
            enabled = False  # Core detaches the triggers before waiting for the script to stop.
            if interruption == "manual_timeout":
                executor.mark_pending_hvac_manual_override()
                return
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            if interruption == "dispatch_cancelled":
                raise asyncio.CancelledError
            raise TimeoutError("the script stop outlasted the suppression call")
        if (domain, service) == ("automation", "turn_on"):
            if first_restore and interruption in {"timeout", "manual_timeout"}:
                first_restore = False
                raise RuntimeError("restoration unavailable on the initial attempt")
            enabled = True
        await dispatch(domain, service, data, **kwargs)

    async def confirm_pending(adapter, entity, expected, **kwargs):
        if entity == automation and expected == "off":
            if interruption == "recovery_cancelled":
                raise asyncio.CancelledError
            return False
        return await confirm(adapter, entity, expected, **kwargs)

    async def run():
        if interruption in {"recovery_cancelled", "dispatch_cancelled"}:
            with pytest.raises(asyncio.CancelledError):
                await executor.async_evaluate(plan)
        else:
            await executor.async_evaluate(plan)
            assert store.data["outcomes"][-1].reason == "hvac_automation_rollback_failed"
        saved = store.data["ownership"]
        assert saved["climate_automations"] == {automation: "on"}
        assert saved["hvac_control"][HVAC_PENDING_AUTOMATION_OFF] == automation
        assert not enabled and hass.states.get(automation).state == "on"

        reloaded = Executor(store, hass=hass, entry_data=entry_data, options=options)
        await reloaded.async_release_hvac_control("test_release")
        assert store.data["ownership"] == {}
        assert enabled
        # The delayed script-stop update publishes the current native enable flag.
        hass.states.values[automation] = FakeState("on" if enabled else "off", {"current": 0})

    monkeypatch.setattr(hass.services, "async_call", dispatch_with_pending_stop)
    monkeypatch.setattr(DaikinHVACAdapter, "_async_confirm_state", confirm_pending)
    asyncio.run(run())

    assert hass.states.get(automation).state == "on"
    assert hass.states.get(head).state == ("cool" if interruption == "manual_timeout" else "dry")
    assert [call for call in hass.services.calls if call[0] != "persistent_notification"] == [
        ("automation", "turn_on", {"entity_id": automation}),
    ]


@pytest.mark.parametrize(
    ("transition", "malformed_zone"),
    [
        ("ownership_flush", False),
        ("ownership_flush_manual", True),
        ("ownership_flush_failed", False),
        ("ownership_flush_cancelled", True),
        ("ownership_flush_failed_without_zone_sync", False),
        ("command_intent", False),
        ("command_intent_cancelled", False),
        ("command_intent_manual", True),
        ("command_intent_retirement_cancelled", False),
        ("command_intent_retirement_failed", False),
        ("confirmation_persist_failed", False),
        ("confirmation_persist_refused", False),
        ("zone_recovery", False),
        ("automation_guard", False),
        ("zone_guard", False),
        ("failed_command_guard", False),
        ("automation_suppressed", False),
        ("automation_suppressed_manual", True),
        ("command_intent_after_stop_actions", False),
        ("automation_restore_failed", True),
        ("automation_restore_cancelled", True),
        ("automation_suppression_failed", True),
        ("automation_suppression_cancelled", False),
        ("automation_suppression_and_restore_failed", True),
        ("automation_rollback_enters_dry", True),
        ("ownership_flush", True),
        ("command_intent", True),
    ],
)
def test_executor_rejects_dry_mode_entered_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    transition: str,
    malformed_zone: bool,
) -> None:
    head, zone = "climate.daikin", "climate.daikin_zone_temperature"
    hass = FakeHass(
        {
            head: FakeState("dry" if transition == "zone_recovery" else "cool", {"temperature": 21}),
            zone: (
                FakeState("off", {"zone_id": 0})
                if transition == "zone_recovery"
                else FakeState("cool", {"zone_id": 0, "temperature": 21})
            ),
        }
    )
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    other_zone = "climate.daikin_other_temperature"
    if malformed_zone:
        registry[other_zone] = registration
        hass.states.values[other_zone] = FakeState("cool", {"zone_id": 1, "temperature": 21})
    manual_dry = transition.endswith("_manual")
    command_cancelled = transition == "command_intent_cancelled"

    def enter_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        if malformed_zone:
            hass.states.values[other_zone] = FakeState("dry", {"zone_id": 1, "temperature": "NaN"})
        if manual_dry:
            executor.mark_pending_hvac_manual_override()

    retirement_failure = {
        "command_intent_retirement_cancelled": asyncio.CancelledError,
        "command_intent_retirement_failed": OSError,
    }.get(transition)
    preparation_failure = {
        "ownership_flush_cancelled": asyncio.CancelledError,
        "ownership_flush_failed": OSError,
        "ownership_flush_failed_without_zone_sync": OSError,
    }.get(transition)
    dry_at_initial_flush = (
        transition in {"ownership_flush", "ownership_flush_manual"} or preparation_failure is not None
    )

    class StoreEnteringDry(FakeStore):
        confirmation_interrupted = False
        retirement_interrupted = False
        mode_intent_saved = False

        async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
            if (
                transition in {"confirmation_persist_failed", "confirmation_persist_refused"}
                and not self.confirmation_interrupted
                and ownership.get("hvac_control", {}).get("command_confirmation")
            ):
                if transition == "confirmation_persist_failed":
                    await super().async_save_ownership(ownership)
                self.confirmation_interrupted = True
                enter_dry()
                raise OSError("initial confirmation intent was not made durable")
            await super().async_save_ownership(ownership)

        async def async_flush(self) -> None:
            if dry_at_initial_flush and self.flush_count == 0:
                enter_dry()
                if preparation_failure is not None:
                    await super().async_flush()
                    raise preparation_failure
            await super().async_flush()
            if (
                retirement_failure is not None
                and self.mode_intent_saved
                and not self.retirement_interrupted
                and not self.data.get("hvac_cycle", {}).get("pending")
            ):
                self.retirement_interrupted = True
                raise retirement_failure

        async def async_save_hvac_cycle(self, cycle: dict[str, Any]) -> None:
            if transition in {
                "command_intent",
                "command_intent_after_stop_actions",
                "command_intent_cancelled",
                "command_intent_manual",
                "command_intent_retirement_cancelled",
                "command_intent_retirement_failed",
                "zone_recovery",
            } and cycle.get("pending"):
                self.mode_intent_saved = True
                enter_dry()
            await super().async_save_hvac_cycle(cycle)
            if command_cancelled and cycle.get("pending"):
                raise asyncio.CancelledError

    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    action = PlanAction(
        "queued-away-off",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"phase": "away_off", "hvac_mode": "off"},
        [],
        ["away_hvac_policy"],
        None,
        1.0,
    )
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]}
    if malformed_zone:
        entry_data[CONF_CLIMATE_ZONES].append(other_zone)
    if transition in {"automation_guard", "zone_guard", "failed_command_guard"}:
        guard_checks = 0

        async def arm_scheduler_guard(*_args: Any, **_kwargs: Any) -> bool:
            nonlocal guard_checks
            guard_checks += 1
            if guard_checks == 2:
                enter_dry()
                return transition != "failed_command_guard"
            return True

        monkeypatch.setattr(DaikinHVACAdapter, "_async_arm_scheduler_guard", arm_scheduler_guard)
    if transition in {"failed_command_guard", "confirmation_persist_failed", "confirmation_persist_refused"}:
        original_call = hass.services.async_call

        async def call_with_mode_feedback(
            domain: str,
            service: str,
            data: dict[str, Any],
            **kwargs: Any,
        ) -> None:
            await original_call(domain, service, data, **kwargs)
            if (domain, service) == ("climate", "set_hvac_mode"):
                hass.states.values[head] = FakeState(data["hvac_mode"], {"temperature": 21})

        monkeypatch.setattr(hass.services, "async_call", call_with_mode_feedback)
    automation = "automation.hvac_schedule"
    restore_cancelled = transition == "automation_restore_cancelled"
    dry_during_automation_rollback = transition == "automation_rollback_enters_dry"
    both_automation_failures = (
        transition == "automation_suppression_and_restore_failed" or dry_during_automation_rollback
    )
    restore_failed = transition == "automation_restore_failed" or both_automation_failures
    suppression_failed = transition == "automation_suppression_failed" or both_automation_failures
    suppression_cancelled = transition == "automation_suppression_cancelled"
    suppression_dispatched = (
        restore_cancelled
        or restore_failed
        or suppression_failed
        or suppression_cancelled
        or command_cancelled
        or retirement_failure is not None
        or transition in {"automation_suppressed", "automation_suppressed_manual", "command_intent_after_stop_actions"}
    )
    if transition == "automation_guard" or suppression_dispatched:
        entry_data[CONF_CLIMATE_AUTOMATIONS] = [automation]
        hass.states.values[automation] = (
            FakeState("off", {})
            if transition == "command_intent_after_stop_actions"
            else FakeState("on", {"current": 0})
        )
    if suppression_cancelled:
        entry_data[CONF_CLIMATE_AUTOMATIONS].extend(["automation.untouched", "automation.disabled"])
        hass.states.values["automation.untouched"] = FakeState("on", {"current": 0})
        hass.states.values["automation.disabled"] = FakeState("off", {"current": 0})
    if suppression_dispatched:
        original_call = hass.services.async_call

        async def call_with_dry_feedback(
            domain: str,
            service: str,
            data: dict[str, Any],
            **kwargs: Any,
        ) -> None:
            if restore_cancelled and (domain, service) == ("automation", "turn_on"):
                raise asyncio.CancelledError
            if restore_failed and (domain, service) == ("automation", "turn_on"):
                if dry_during_automation_rollback:
                    recovery = store.data["ownership"]
                    assert recovery["climate_automations"] == {automation: "on"}
                    assert not recovery["hvac_control"].get("zone_states")
                    assert "main_state" not in recovery["hvac_control"]
                    await asyncio.sleep(0)
                    enter_dry()
                raise RuntimeError("automation recovery unavailable")
            await original_call(domain, service, data, **kwargs)
            if (domain, service) == ("automation", "turn_off"):
                hass.states.values[automation] = FakeState("off", {"current": 0})
                if (
                    transition != "command_intent_after_stop_actions"
                    and not command_cancelled
                    and retirement_failure is None
                    and not dry_during_automation_rollback
                ):
                    enter_dry()
                if suppression_failed:
                    raise RuntimeError("suppression lost its service response")
                if suppression_cancelled:
                    raise asyncio.CancelledError

        monkeypatch.setattr(hass.services, "async_call", call_with_dry_feedback)
    if transition == "zone_guard":
        entry_data[CONF_CLIMATE_ZONES].append("switch.zone")
        hass.states.values["switch.zone"] = FakeState("off", {})
        action = replace(action, desired_state={"hvac_mode": "cool", "enable_zones": True})
    if restore_cancelled or both_automation_failures or retirement_failure is not None:
        action = replace(
            action,
            desired_state={
                **action.desired_state,
                "enable_zones": True,
                "configured_zones_only": True,
            },
        )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = StoreEnteringDry()
    if manual_dry:
        store.data["ownership"] = {
            "hvac_control": {
                "phase": "preconditioning",
                "main_state_committed": True,
                "main_state": {"hvac_mode": "cool", "target_temperature": 19},
            }
        }
    executor = Executor(
        store,
        hass=hass,
        entry_data=entry_data,
        options={
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: transition != "ownership_flush_failed_without_zone_sync",
        },
    )
    _arm_store(store, executor)
    log_state = SimpleNamespace()
    executor.log_dry_takeover_transition = partial(EnergyPlannerCoordinator._log_dry_takeover_transition, log_state)
    caplog.set_level(logging.INFO, logger=EnergyPlannerCoordinator.__module__)

    if preparation_failure is not None:
        with pytest.raises(preparation_failure):
            asyncio.run(executor.async_evaluate(plan))
        if transition == "ownership_flush_failed_without_zone_sync":
            assert store.data["ownership"]["hvac_control"]["main_state"]["hvac_mode"] == "cool"
            assert store.flush_count == 1
            assert not getattr(log_state, "_dry_takeover_blocked", False)
        else:
            assert store.data["ownership"] == {}
            assert store.flush_count >= 2
            assert log_state._dry_takeover_blocked is True
        assert hass.states.get(head).state == "dry"
        assert not hass.services.calls
        return

    if restore_cancelled or suppression_cancelled or command_cancelled or retirement_failure is not None:
        with pytest.raises(retirement_failure or asyncio.CancelledError):
            asyncio.run(executor.async_evaluate(plan))
        recovery = store.data["ownership"]
        assert recovery["climate_automations"] == {automation: "on"}
        assert not recovery.get("hvac_control", {}).get("zone_states")
        assert "main_state" not in recovery.get("hvac_control", {})
        assert "command_confirmation" not in recovery.get("hvac_control", {})
        assert not store.data.get("hvac_cycle", {}).get("pending")
        assert hass.services.calls == [("automation", "turn_off", {"entity_id": automation, "stop_actions": True})]
        assert store.flush_count >= 2
        assert log_state._dry_takeover_blocked is True
        assert hass.states.get(head).state == "dry"
        restore_cancelled = False
        hass.services.calls.clear()
        release = replace(action, kind=ActionKind.RELEASE_HVAC, desired_state={})
        assert asyncio.run(executor.async_evaluate(replace(plan, actions=[release]))) is release
        assert store.data["ownership"] == {}
        assert hass.states.get(head).state == "dry"
        assert [call for call in hass.services.calls if call[0] != "persistent_notification"] == [
            ("automation", "turn_on", {"entity_id": automation}),
        ]
        return

    assert asyncio.run(executor.async_evaluate(plan)) is None
    assert hass.states.get(head).state == "dry"
    outcome = store.data["outcomes"][-1]
    assert outcome.command_sent is suppression_dispatched
    expected = [HVAC_DRY_ZONE_TARGETS_ABSENT]
    if malformed_zone:
        expected.insert(0, "climate_zone_target_unavailable")
    assert outcome.capability_issues == expected
    if restore_failed:
        assert outcome.result == OutcomeResult.FAILED
        expected_reason = (
            "hvac_automation_rollback_failed" if suppression_failed else "hvac_acquisition_rollback_failed"
        )
        assert outcome.reason == expected_reason
        assert store.data["ownership"]["climate_automations"] == {automation: "on"}
        assert store.data["ownership"]["hvac_control"]["zone_states"] == {}
        assert "main_state" not in store.data["ownership"]["hvac_control"]
        assert hass.services.calls == [("automation", "turn_off", {"entity_id": automation, "stop_actions": True})]
        if both_automation_failures:
            restore_failed = False
            hass.services.calls.clear()
            release = replace(action, kind=ActionKind.RELEASE_HVAC, desired_state={})
            assert asyncio.run(executor.async_evaluate(replace(plan, actions=[release]))) is release
            assert store.data["ownership"] == {}
            assert hass.states.get(head).state == "dry"
            assert [call for call in hass.services.calls if call[0] != "persistent_notification"] == [
                ("automation", "turn_on", {"entity_id": automation}),
            ]
        return
    if suppression_failed:
        assert outcome.result == OutcomeResult.FAILED
        assert outcome.reason == "hvac_automation_service_failed"
        assert hass.states.get(automation).state == "on"
        assert [(domain, service) for domain, service, _ in hass.services.calls] == [
            ("automation", "turn_off"),
            ("automation", "turn_on"),
        ]
        assert log_state._dry_takeover_blocked is True
        return
    assert outcome.result == OutcomeResult.REJECTED, (outcome.reason, hass.services.calls)
    assert store.flush_count >= 2
    assert outcome.reason.split(",") == (
        ["manual_hvac_override_detected"] if transition == "ownership_flush_manual" else expected
    )
    if manual_dry:
        assert store.data["ownership"]["hvac_control"]["phase"] == "preconditioning"
        assert "main_state" not in store.data["ownership"]["hvac_control"]
    else:
        assert store.data["ownership"] == {}
    assert not store.data.get("control_pause")
    assert not store.data.get("action_attempts")
    assert not store.data.get("hvac_cycle", {}).get("pending")
    if transition in {"automation_suppressed", "automation_suppressed_manual"}:
        assert hass.states.get(automation).state == "on"
        assert [(domain, service) for domain, service, _ in hass.services.calls] == [
            ("automation", "turn_off"),
            ("automation", "turn_on"),
        ]
    elif transition == "command_intent_after_stop_actions":
        assert hass.states.get(automation).state == "off"
        assert hass.services.calls == [("automation", "turn_off", {"entity_id": automation, "stop_actions": True})]
    else:
        assert not hass.services.calls
    # Only execution observes these transitions between planner refreshes.
    hass.states.values[head] = FakeState("cool", {"temperature": 21})
    hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 21})
    for _ in range(2):
        assert not asyncio.run(executor._async_reject_live_dry_takeover(action, now, plan.plan_id))
    hass.states.values[head] = FakeState("dry", {"temperature": 21})
    hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
    for _ in range(2):
        assert asyncio.run(executor._async_reject_live_dry_takeover(action, now, plan.plan_id))
    assert [
        (record.message, record.levelno)
        for record in caplog.records
        if record.name == EnergyPlannerCoordinator.__module__
    ] == [
        (HVAC_DRY_TAKEOVER_SUMMARY, logging.INFO),
        ("Daikin Dry mode no longer blocks HVAC takeover", logging.INFO),
        (HVAC_DRY_TAKEOVER_SUMMARY, logging.INFO),
    ]


@pytest.mark.parametrize(
    "prior_state",
    [
        "pending",
        "superseded",
        "confirmed",
        "save_failed",
        "late_head",
        "late_zone",
        "during_completion",
        "cancelled_late_head",
        "cancelled_late_zone",
        "cancelled_initial_flush",
        "cancelled_during_recovery_save",
        "cancelled_during_completion",
        "settled_head_target",
        "cancelled_initial_flush_and_recovery_failure",
    ],
)
def test_dry_retires_only_the_unsent_confirmation(monkeypatch: pytest.MonkeyPatch, prior_state: str) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    head, zone = "climate.daikin", "climate.bedroom"
    hass = FakeHass(
        {
            head: FakeState("cool", {"temperature": 21}),
            zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        }
    )
    registered = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registered)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    zone_superseded = prior_state in {"late_zone", "cancelled_late_zone", "cancelled_during_completion"}
    cancel_after_intent = prior_state in {"cancelled_late_head", "cancelled_late_zone"}
    cancel_initial_flush = prior_state.startswith("cancelled_initial_flush")
    recovery_save_fails = prior_state == "cancelled_initial_flush_and_recovery_failure"
    save_error = OSError("recovery flush failed")
    cancel_recovery_save = prior_state == "cancelled_during_recovery_save"
    cancel_completion = prior_state == "cancelled_during_completion"
    settled_head_target = prior_state == "settled_head_target"
    prior = {
        "context_id": "earlier-accepted-command",
        "entity_id": zone if zone_superseded else head,
        "service": "set_temperature" if settled_head_target else "set_hvac_mode",
        "requested": {"temperature": 21} if settled_head_target else {"hvac_mode": "cool"},
        "issued_at": (now - timedelta(seconds=20)).isoformat(),
        "deadline": (now + timedelta(seconds=160)).isoformat(),
    }

    class StoreEnteringDry(FakeStore):
        entered_dry = False
        recovery_saves = 0
        superseded_during_save = False

        def enter_dry(self) -> None:
            self.entered_dry = True
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

        async def async_flush(self) -> None:
            await super().async_flush()
            if cancel_initial_flush and self.flush_count == 1:
                self.enter_dry()
                raise asyncio.CancelledError
            if recovery_save_fails:
                raise save_error

        async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
            record = ownership.get("hvac_control", {}).get("command_confirmation")
            if not self.entered_dry and record and record["context_id"] != prior["context_id"]:
                if settled_head_target:
                    assert record["entity_id"] == zone
                    assert "command_confirmation" not in self.data["ownership"]["hvac_control"]
                self.enter_dry()
                if prior_state == "save_failed":
                    raise OSError("could not save the replacement confirmation")
                if prior_state == "superseded":
                    executor.mark_pending_hvac_manual_override()
                if cancel_after_intent:
                    await super().async_save_ownership(ownership)
                    raise asyncio.CancelledError
            await super().async_save_ownership(ownership)
            if self.entered_dry and record == prior:
                self.recovery_saves += 1
                if (
                    self.recovery_saves == 1
                    and prior_state
                    in {
                        "late_head",
                        "late_zone",
                        "cancelled_late_head",
                        "cancelled_late_zone",
                        "cancelled_initial_flush",
                        "cancelled_during_recovery_save",
                    }
                    or self.recovery_saves == 2
                    and (prior_state == "during_completion" or cancel_completion)
                ):
                    await asyncio.sleep(0)
                    self.superseded_during_save = (
                        executor.mark_pending_hvac_zone_manual_override(zone)
                        if zone_superseded
                        else executor.mark_pending_hvac_manual_override()
                    )
                    if cancel_recovery_save or cancel_completion:
                        raise asyncio.CancelledError

    store = StoreEnteringDry()
    store.data["ownership"] = {
        "hvac_control": {
            "main_state": {"hvac_mode": "cool", "target_temperature": 21},
            "main_state_committed": True,
            "command_confirmation": prior,
            "zone_states": {zone: {"target_temperature": 21}},
        }
    }
    if prior_state == "confirmed":
        store.data["hvac_cycle"] = {"entity_id": head, "confirmed_context_id": prior["context_id"]}
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    _arm_store(store, executor)
    desired = {"hvac_mode": "cool", "target_temperature": 20}
    if settled_head_target:
        desired.update(target_temperature=21, enable_zones=True, configured_zones_only=True, zone_targets={zone: 20})
    action = PlanAction(
        "upcoming",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        desired,
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    if cancel_after_intent or cancel_initial_flush or cancel_recovery_save or cancel_completion:
        with pytest.raises(asyncio.CancelledError) as caught:
            asyncio.run(executor.async_evaluate(plan))
        if recovery_save_fails:
            assert caught.value.__cause__ is save_error
        assert store.data["outcomes"] == []
    else:
        assert asyncio.run(executor.async_evaluate(plan)) is None
        assert store.data["outcomes"][-1].capability_issues == [HVAC_DRY_ZONE_TARGETS_ABSENT]

    assert store.entered_dry
    control = store.data["ownership"]["hvac_control"]
    expected_prior = prior if prior_state in {"pending", "save_failed"} or recovery_save_fails else None
    assert control.get("command_confirmation") == expected_prior
    if settled_head_target:
        assert not Executor(store).hvac_feedback_commands
    if not recovery_save_fails and (
        prior_state in {"late_head", "late_zone", "during_completion"} or prior_state.startswith("cancelled_")
    ):
        assert store.superseded_during_save
        assert not Executor(store).hvac_feedback_commands
        if zone_superseded:
            assert zone not in control["zone_states"]
        else:
            assert "main_state" not in control
    assert hass.services.calls == []


@pytest.mark.parametrize(
    "save_boundary",
    [
        "completion",
        "interrupted_rate_limit",
        "interrupted_provisional_flush",
        "interrupted_rate_limit_and_save_failure",
    ],
)
def test_takeover_does_not_retain_zone_superseded_during_persistence(
    monkeypatch: pytest.MonkeyPatch,
    save_boundary: str,
) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    head, zone, adjacent, automation = "climate.daikin", "climate.bedroom", "climate.main", "automation.climate"
    hass = FakeHass({head: "cool", zone: "cool", adjacent: "cool", automation: FakeState("on", {"current": 0})})
    completion_save_fails = save_boundary == "interrupted_rate_limit_and_save_failure"
    save_error = OSError("could not save completed ownership")

    class StoreWithManualZoneChange(FakeStore):
        marked = False

        async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
            await super().async_save_ownership(ownership)
            if completion_save_fails and self.marked:
                raise save_error
            if (
                save_boundary == "completion"
                and ownership.get("hvac_control", {}).get("main_state_committed")
                and not self.marked
            ):
                await asyncio.sleep(0)
                self.marked = executor.mark_pending_hvac_zone_manual_override(zone)

        async def async_save_command_rate_limits(self, limits: dict[str, Any]) -> None:
            await super().async_save_command_rate_limits(limits)
            if save_boundary.startswith("interrupted_rate_limit"):
                self.marked = executor.mark_pending_hvac_zone_manual_override(zone)
                raise asyncio.CancelledError

        async def async_flush(self) -> None:
            await super().async_flush()
            if save_boundary == "interrupted_provisional_flush" and self.flush_count == 1:
                hass.states.values[zone] = FakeState("cool", {"temperature": 22})
                self.marked = executor.mark_pending_hvac_zone_manual_override(zone)
                raise asyncio.CancelledError

    store = StoreWithManualZoneChange()
    if save_boundary == "interrupted_provisional_flush":
        store.data["ownership"] = {
            "hvac_control": {
                "main_state_committed": True,
                "zone_states": {
                    zone: {"target_temperature": 20.0},
                    adjacent: {"target_temperature": 21.0},
                },
            }
        }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_DAIKIN_CLIMATE: head,
            CONF_CLIMATE_ZONES: [zone, adjacent],
            CONF_CLIMATE_AUTOMATIONS: [automation],
        },
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    _arm_store(store, executor)
    action = PlanAction(
        "cool",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "cool", "enable_zones": True, "configured_zones_only": True},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    if save_boundary.startswith("interrupted"):
        with pytest.raises(asyncio.CancelledError) as caught:
            asyncio.run(executor.async_evaluate(plan))
        assert caught.value.__cause__ is (save_error if completion_save_fails else None)
    else:
        assert asyncio.run(executor.async_evaluate(plan)) is None
        outcome = store.data["outcomes"][-1]
        assert outcome.result == OutcomeResult.APPLIED, outcome.reason
    assert store.marked
    assert store.data["ownership"]["hvac_control"]["zone_states"] == {adjacent: {"target_temperature": 21.0}}
    if save_boundary == "interrupted_provisional_flush":
        assert hass.services.calls == []
        assert hass.states.get(zone).attributes["temperature"] == 22


@pytest.mark.parametrize(
    ("entity", "mode", "malformed", "boundary"),
    [
        ("head", "cool", False, "ownership"),
        ("zone", "cool", "NaN", "ownership"),
        ("zone", "dry", "NaN", "ownership"),
        ("zone", "cool", None, "ownership"),
        ("zone", "cool", None, "confirmation"),
        ("zone", "unavailable", None, "ownership"),
        ("zone", "unavailable", None, "confirmation"),
        ("head", "unavailable", None, "confirmation"),
        ("zone", "cool", None, "deferred_zone"),
        pytest.param(
            "zone", "cool", 10**400, "confirmation_after_suppression", id="oversized-setpoint-after-suppression"
        ),
    ],
)
def test_hvac_revalidates_rollback_target_after_persistence(
    monkeypatch: pytest.MonkeyPatch,
    entity: str,
    mode: str,
    malformed: Any,
    boundary: str,
) -> None:
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    head, zone, automation = "climate.daikin", "climate.bedroom", "automation.climate"
    initially_deferred = boundary == "deferred_zone"
    suppression_only = initially_deferred or mode == "unavailable" and boundary == "ownership"
    after_suppression = boundary == "confirmation_after_suppression"
    hass = FakeHass(
        {
            head: FakeState("cool", {"temperature": 21}),
            zone: FakeState("off", {"zone_id": 0})
            if initially_deferred
            else FakeState("cool", {"zone_id": 0, "temperature": 21}),
            automation: FakeState("on", {"current": 0}) if suppression_only or after_suppression else "off",
        }
    )
    registered = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registered)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))

    class StoreWithBadTarget(FakeStore):
        async def change_targets(self) -> None:
            await asyncio.sleep(0)
            if after_suppression:
                assert hass.states.get(automation).state == "off"
                hass.states.values[automation] = FakeState("off", {"current": 0})
            hass.states.values[head] = FakeState(
                mode if entity == "head" or mode == "dry" else "cool",
                {"temperature": malformed if entity == "head" else 21},
            )
            hass.states.values[zone] = FakeState(
                mode if entity == "zone" or mode == "dry" else "cool",
                {"zone_id": 0, "temperature": malformed if entity == "zone" else 21},
            )

        async def async_flush(self) -> None:
            if boundary in {"ownership", "deferred_zone"} and self.flush_count == 0:
                if initially_deferred:
                    hass.states.values[zone] = FakeState("unavailable", {"zone_id": 0})
                await self.change_targets()
            await super().async_flush()

        async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
            await super().async_save_ownership(ownership)
            if boundary in {"confirmation", "confirmation_after_suppression"} and ownership.get("hvac_control", {}).get(
                "command_confirmation"
            ):
                await self.change_targets()

    store = StoreWithBadTarget()
    store.data["ownership"] = {
        "hvac_control": {
            "main_state": {"hvac_mode": "cool", "target_temperature": 21},
            "main_state_committed": True,
            "zone_states": {} if initially_deferred else {zone: {"target_temperature": 21}},
        }
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_DAIKIN_CLIMATE: head,
            CONF_CLIMATE_ZONES: [zone],
            CONF_CLIMATE_AUTOMATIONS: [automation] if suppression_only or after_suppression else [],
        },
        options={CONF_CLIMATE_CONTROL_ENABLED: True, CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True},
    )
    _arm_store(store, executor)
    action = PlanAction(
        "cool",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"suppress_automations": True}
        if suppression_only
        else {"hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )

    assert asyncio.run(executor.async_evaluate(plan)) is None

    if mode == "unavailable":
        expected = "daikin_climate_unavailable" if entity == "head" else "climate_zone_unavailable"
    else:
        expected = "main_climate_target_unavailable" if entity == "head" else "climate_zone_target_unavailable"
    refusal = store.data["outcomes"][-1]
    assert refusal.reason == expected
    assert refusal.result == (OutcomeResult.FAILED if after_suppression else OutcomeResult.REJECTED)
    assert refusal.command_sent is after_suppression
    assert refusal.capability_issues == [expected]
    assert [(domain, service) for domain, service, _ in hass.services.calls] == (
        [("automation", "turn_off"), ("automation", "turn_on")] if after_suppression else []
    )


def test_plan_fallback_notifications_can_be_disabled() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["input_health_unsafe", "daikin_climate_unavailable"],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(
        store,
        hass=hass,
        options={CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED: False},
    )

    asyncio.run(
        executor.async_notify_plan_fallback(
            plan,
            ["input_health_unsafe", "grid_import_limit_exceeded"],
        )
    )

    assert hass.services.calls == [
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_plan_unsafe"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_grid_limit_fallback"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_ev_infeasible"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_hvac_capability"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_haeo_fallback"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_ev_interrupted"},
        ),
    ]


def test_plan_fallback_notification_ignores_self_recovering_stale_input() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["amber_import_price_stale"],
    )
    hass = FakeHass()

    asyncio.run(Executor(FakeStore(), hass=hass).async_notify_plan_fallback(plan, ["input_health_unsafe"]))

    assert all(call[1] == "dismiss" for call in hass.services.calls)


def test_actionable_notification_is_not_recreated_until_condition_changes() -> None:
    class RecoveringServices(FakeServices):
        def __init__(self, states: FakeStates) -> None:
            super().__init__(states)
            self.available = False
            self.fail_next_call = False

        def has_service(self, domain: str, service: str) -> bool:
            return self.available

        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            if self.fail_next_call and service == "create":
                self.fail_next_call = False
                raise RuntimeError("temporary notification failure")
            await super().async_call(domain, service, data, blocking)

    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["daikin_climate_unavailable"],
    )
    hass = FakeHass()
    hass.services = RecoveringServices(hass.states)
    executor = Executor(FakeStore(), hass=hass)

    # An unavailable service and a transient call failure must not mark the
    # notification as delivered; the next refresh should retry it.
    violations = ["input_health_unsafe"]
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))
    hass.services.available = True
    hass.services.fail_next_call = True
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))

    create_calls = [
        call
        for call in hass.services.calls
        if call[0:2] == ("persistent_notification", "create")
        and call[2]["notification_id"] == "ha_energy_planner_plan_unsafe"
    ]
    assert len(create_calls) == 1

    plan.input_issues = []
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))
    plan.input_issues = ["daikin_climate_unavailable"]
    asyncio.run(executor.async_notify_plan_fallback(plan, violations))

    create_calls = [
        call
        for call in hass.services.calls
        if call[0:2] == ("persistent_notification", "create")
        and call[2]["notification_id"] == "ha_energy_planner_plan_unsafe"
    ]
    assert len(create_calls) == 2


def test_plan_fallback_notifications_are_dismissed_when_planner_disabled() -> None:
    now = datetime.now(UTC)
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.DISABLED,
        summary="test",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
        input_issues=["input_health_unsafe", "daikin_climate_unavailable"],
    )
    store = FakeStore()
    hass = FakeHass()
    executor = Executor(store, hass=hass)

    asyncio.run(executor.async_notify_plan_fallback(plan, ["input_health_unsafe"]))

    assert hass.services.calls == [
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_plan_unsafe"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_grid_limit_fallback"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_ev_infeasible"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_hvac_capability"},
        ),
        (
            "persistent_notification",
            "dismiss",
            {"notification_id": "ha_energy_planner_haeo_fallback"},
        ),
        ("persistent_notification", "dismiss", {"notification_id": "ha_energy_planner_ev_interrupted"}),
    ]


def test_startup_recovery_notification_is_deduplicated_and_dismissed() -> None:
    hass = FakeHass()
    executor = Executor(
        FakeStore(),
        hass=hass,
        entry_id="entry-1",
        entry_title="Garage EV",
    )

    executor.notification_grace_until = datetime.now(UTC) + timedelta(minutes=30)
    asyncio.run(executor.async_notify_startup_recovery_unsafe("entity_unavailable"))
    assert not hass.services.calls
    executor.notification_grace_until = None
    asyncio.run(executor.async_notify_startup_recovery_unsafe("entity_unavailable"))
    asyncio.run(executor.async_notify_startup_recovery_unsafe("entity_unavailable"))
    from custom_components.ha_energy_planner.startup_recovery import dependency_reason

    dry = dependency_reason(SimpleNamespace(pending_areas=("hvac",)), HVAC_DRY_ZONE_TARGETS_ABSENT)
    asyncio.run(executor.async_notify_startup_recovery_unsafe(dry))
    asyncio.run(executor.async_notify_startup_recovery_unsafe("control_paused"))
    asyncio.run(executor.async_notify_startup_recovery_unsafe(HVAC_DRY_ZONE_TARGETS_ABSENT))

    create_calls = [call for call in hass.services.calls if call[1] == "create"]
    assert len(create_calls) == 1
    assert create_calls[0][2]["notification_id"] == ("ha_energy_planner_startup_recovery_entry-1")
    assert "retry when inputs change and every 30 seconds" in create_calls[0][2]["message"]
    assert hass.services.calls[-1] == (
        "persistent_notification",
        "dismiss",
        {"notification_id": "ha_energy_planner_startup_recovery_entry-1"},
    )


@pytest.fixture
def ev_start_execution() -> tuple[EnergyPlan, FakeStore, FakeHass, Executor]:
    """Provide an armed automatic start with a cost comparison."""
    now = datetime.now(UTC)
    comparison = {
        "decision": "start_now",
        "reason": "ev_start_clear_saving",
        "start_now": {"start": now.isoformat(), "estimated_cost": 0.10},
        "wait": {"start": (now + timedelta(minutes=5)).isoformat(), "estimated_cost": 0.20},
    }
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"charging_required_now": True, "start_comparison": comparison},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_start": "off",
            "input_boolean.ev_stop": "on",
        }
    )
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
        },
    )
    _arm_store(store, executor)

    return plan, store, hass, executor


def _assert_ev_start_dispatch(plan: EnergyPlan, outcome: ActionOutcome) -> None:
    from custom_components.ha_energy_planner.storage import _audit_entry

    assert outcome.command_sent is True
    assert outcome.desired_state["start_comparison"] == plan.actions[0].desired_state["start_comparison"]
    assert outcome.ev_start_dispatched_at is not None
    assert _audit_entry(outcome)["ev_start_dispatched_at"] == outcome.ev_start_dispatched_at.isoformat()


def test_executor_preserves_ev_start_evidence_and_ownership(
    ev_start_execution: tuple[EnergyPlan, FakeStore, FakeHass, Executor],
) -> None:
    plan, store, hass, executor = ev_start_execution

    asyncio.run(executor.async_evaluate(plan, _context(plan.created_at)))
    asyncio.run(executor.async_evaluate(plan, _context(plan.created_at)))

    assert hass.states.values["input_boolean.ev_start"] == "on"
    assert store.data["ownership"]["ev_smart_charging_state"][CONF_EV_CHARGER] == "off"
    assert store.data["ev_start_dispatches"][0].result is OutcomeResult.PENDING
    _assert_ev_start_dispatch(plan, store.data["outcomes"][0])


def test_executor_keeps_the_ev_stop_timer_when_audit_save_fails(
    ev_start_execution: tuple[EnergyPlan, FakeStore, FakeHass, Executor],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    plan, store, _, executor = ev_start_execution
    deadline = plan.created_at + timedelta(seconds=30)
    plan.actions[0].desired_state["optimization"] = {"conservative_completion": deadline.isoformat()}
    deadlines: list[datetime | None] = []
    executor.ev_allocation_deadline_callback = deadlines.append
    monkeypatch.setattr(executor, "_ev_start_headroom_available", lambda *_: True)

    async def fail_audit_flush() -> None:
        if store.data.get("ev_start_dispatches"):
            raise OSError("audit storage unavailable")

    async def execute_and_observe_audit_failure() -> None:
        await executor.async_evaluate(plan, _context(plan.created_at), plan_is_current=lambda: True)
        await asyncio.sleep(0)

    monkeypatch.setattr(store, "async_flush", fail_audit_flush)
    asyncio.run(execute_and_observe_audit_failure())

    assert deadlines == [deadline]
    assert store.data["outcomes"][0].result is OutcomeResult.APPLIED
    assert "Unable to save EV start dispatch evidence" in caplog.text
    _assert_ev_start_dispatch(plan, store.data["outcomes"][0])


def test_executor_records_one_ev_start_decision_across_confirmation_retries(
    ev_start_execution: tuple[EnergyPlan, FakeStore, FakeHass, Executor],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, store, hass, executor = ev_start_execution
    executor.entry_data[CONF_EV_CHARGING] = "binary_sensor.ev_charging"
    executor.options[CONF_EV_CONFIRMATION_TIMEOUT_SECONDS] = 0
    hass.states.values["binary_sensor.ev_charging"] = "off"
    _arm_store(store, executor)
    original = hass.services.async_call
    starts = 0

    async def start_on_retry(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
        *,
        context: Context | None = None,
    ) -> None:
        nonlocal starts
        if domain == "input_boolean" and service == "turn_on":
            starts += 1
            if starts == 1:
                return
            hass.states.values["binary_sensor.ev_charging"] = "on"
        await original(domain, service, data, blocking, context=context)

    monkeypatch.setattr(hass.services, "async_call", start_on_retry)
    asyncio.run(executor.async_evaluate(plan, _context(plan.created_at)))

    assert starts == 2
    assert len(store.data["ev_start_dispatches"]) == 1
    assert store.data["outcomes"][0].result is OutcomeResult.APPLIED
    _assert_ev_start_dispatch(plan, store.data["outcomes"][0])


def test_executor_records_ev_dispatch_when_the_start_service_is_cancelled(
    ev_start_execution: tuple[EnergyPlan, FakeStore, FakeHass, Executor],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, store, hass, executor = ev_start_execution
    original = hass.services.async_call

    async def cancel_after_start(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
        *,
        context: Context | None = None,
    ) -> None:
        await original(domain, service, data, blocking, context=context)
        raise asyncio.CancelledError

    monkeypatch.setattr(hass.services, "async_call", cancel_after_start)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(executor.async_evaluate(plan, _context(plan.created_at)))

    assert hass.states.values["input_boolean.ev_start"] == "on"
    assert store.data["outcomes"][0].reason == "ev_start_confirmation_interrupted"
    _assert_ev_start_dispatch(plan, store.data["outcomes"][0])


def test_executor_preserves_ev_dispatch_when_followup_is_cancelled(
    ev_start_execution: tuple[EnergyPlan, FakeStore, FakeHass, Executor],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, store, hass, executor = ev_start_execution
    dismiss = executor._async_dismiss_plan_fallback_notification

    async def cancel_after_confirmation(notification_id: str) -> None:
        if hass.states.values["input_boolean.ev_start"] == "on":
            raise asyncio.CancelledError
        await dismiss(notification_id)

    monkeypatch.setattr(executor, "_async_dismiss_plan_fallback_notification", cancel_after_confirmation)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(executor.async_evaluate(plan, _context(plan.created_at)))

    assert hass.states.values["input_boolean.ev_start"] == "on"
    pending = store.data["ev_start_dispatches"][0]
    assert pending.result is OutcomeResult.PENDING
    _assert_ev_start_dispatch(plan, pending)


def test_executor_rate_limits_repeated_device_command() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    store.data["command_rate_limits"] = {"ev:ev_start": now.isoformat()}
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_start": "off",
            "input_boolean.ev_stop": "on",
        }
    )
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_COMMAND_RATE_LIMIT_SECONDS: 3600,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["outcomes"][0].result == "rejected"
    assert store.data["outcomes"][0].reason == "device_command_rate_limited"
    assert hass.services.calls == []
    assert hass.states.values["input_boolean.ev_start"] == "off"


def test_executor_detects_recent_ev_external_conflict_and_pauses_control() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    store = FakeStore()
    store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "service_target": "input_boolean.ev_start",
            "desired_state": {"charging_required_now": True},
            "post_state": {"input_boolean.ev_start": "on"},
        }
    ]
    executor = Executor(
        store,
        hass=FakeHass({"input_boolean.ev_start": "off"}),
        entry_data={CONF_EV_CHARGER: "input_boolean.ev_start"},
    )

    assert executor._observed_conflict_reason(action, now) == "external_ev_charging_conflict"
    action.kind = ActionKind.EV_SCHEDULE
    assert executor._observed_conflict_reason(action, now) == "external_ev_charging_conflict"
    store.data["execution_audit"][-1].update(
        {
            "kind": "ev_schedule",
            "desired_state": {},
        }
    )
    assert executor._observed_conflict_reason(action, now) == "external_ev_charging_conflict"
    store.data["execution_audit"][-1].update(
        {
            "kind": "ev_stop",
            "service_target": "input_boolean.ev_stop",
            "desired_state": {"charging_required_now": False},
        }
    )
    assert executor._observed_conflict_reason(action, now) is None
    store.data["execution_audit"][-1].update(
        {
            "kind": "ev_start",
            "service_target": "input_boolean.other_ev_start",
            "desired_state": {"charging_required_now": True},
        }
    )
    assert executor._observed_conflict_reason(action, now) is None
    asyncio.run(
        executor._async_pause_asset_control(
            ActionAsset.EV,
            now,
            "external_ev_charging_conflict",
            timedelta(minutes=2),
        )
    )
    assert store.data["control_pause"]["assets"] == ["ev"]
    assert store.data["control_pause"]["reason"] == "external_ev_charging_conflict"


def test_executor_ev_conflict_uses_actual_command_and_feedback_entities() -> None:
    now = datetime.now(UTC)
    keep_on_action = PlanAction(
        action_id="keep-on",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"keep_charger_on": True},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    keep_on_entry_data = {
        CONF_EV_CHARGER: "switch.ev_control",
        CONF_EV_CHARGING: "binary_sensor.ev_charging",
    }
    keep_on_store = FakeStore()
    keep_on_executor = Executor(
        keep_on_store,
        hass=FakeHass(
            {
                "switch.ev_control": "off",
                "button.ev_start": "unknown",
                "binary_sensor.ev_charging": "fully_charged",
            }
        ),
        entry_data=keep_on_entry_data,
    )
    keep_on_outcome = keep_on_executor._action_outcome(
        keep_on_action,
        now,
        result=OutcomeResult.APPLIED,
        reason="ev_charger_enabled_for_preconditioning",
        pre_state={},
        post_state={},
        plan_id="plan-1",
    )
    keep_on_store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "service_target": keep_on_outcome.service_target,
            "desired_state": {"keep_charger_on": True},
            "post_state": {},
        }
    ]

    assert keep_on_outcome.service_target == "switch.ev_control"
    assert keep_on_executor._observed_conflict_reason(keep_on_action, now) == "external_ev_charging_conflict"

    button_action = PlanAction(
        action_id="button-start",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    button_store = FakeStore()
    button_store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "service_target": "button.ev_start",
            "desired_state": {},
            "post_state": {},
        }
    ]
    button_hass = FakeHass(
        {
            "button.ev_start": "unknown",
            "binary_sensor.ev_charging": "off",
        }
    )
    button_executor = Executor(
        button_store,
        hass=button_hass,
        entry_data={
            CONF_EV_CHARGER: "button.ev_start",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
        },
    )

    for stopped_state in ("off", "connected_not_charging"):
        button_hass.states.values["binary_sensor.ev_charging"] = stopped_state
        assert button_executor._observed_conflict_reason(button_action, now) == "external_ev_charging_conflict"
    for expected_state in (
        "charging",
        "fully_charged",
        "disconnected",
        "unplugged",
        "not_plugged_in",
        "unavailable",
    ):
        button_hass.states.values["binary_sensor.ev_charging"] = expected_state
        assert button_executor._observed_conflict_reason(button_action, now) is None
    button_hass.states.values.pop("binary_sensor.ev_charging")
    assert button_executor._observed_conflict_reason(button_action, now) is None

    stateful_store = FakeStore()
    stateful_store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "service_target": "switch.ev_control",
            "desired_state": {},
            "post_state": {},
        }
    ]
    stateful_hass = FakeHass(
        {
            "switch.ev_control": "off",
            "binary_sensor.ev_charging": "unavailable",
        }
    )
    stateful_executor = Executor(
        stateful_store,
        hass=stateful_hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev_control",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
        },
    )

    assert stateful_executor._observed_conflict_reason(button_action, now) == "external_ev_charging_conflict"
    stateful_hass.states.values.pop("binary_sensor.ev_charging")
    assert stateful_executor._observed_conflict_reason(button_action, now) == "external_ev_charging_conflict"
    stateful_hass.states.values["switch.ev_control"] = "unavailable"
    assert stateful_executor._observed_conflict_reason(button_action, now) is None


def test_executor_detects_recent_enphase_external_conflict() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="enphase",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.ENPHASE,
        kind=ActionKind.SET_PROFILE,
        desired_state={"profile": "Self-Consumption"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=1.0,
        confidence=1.0,
    )
    store = FakeStore()
    store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "enphase",
            "result": "applied",
            "post_state": {"profile": "Self-Consumption"},
        }
    ]
    executor = Executor(
        store,
        hass=FakeHass({"input_select.enphase_profile": "AI Optimisation"}),
        entry_data={
            CONF_ENPHASE_PROFILE: "input_select.enphase_profile",
            CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "input_select.select_option",
        },
    )

    assert executor._observed_conflict_reason(action, now) == "external_enphase_profile_conflict"
    executor.hass.states.values.pop("input_select.enphase_profile")
    assert executor._observed_conflict_reason(action, now) is None


def test_executor_conflict_helpers_cover_defensive_branches() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now,
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    store_without_pause_method = SimpleNamespace(data={})
    asyncio.run(
        Executor(store_without_pause_method)._async_pause_asset_control(
            ActionAsset.EV,
            now,
            "pause_reason",
            timedelta(minutes=1),
        )
    )
    assert store_without_pause_method.data["control_pause"]["reason"] == "pause_reason"

    assert executor_module._entity_id_from_service_target(None) is None
    assert executor_module._latest_applied_audit_for_asset("bad", ActionAsset.EV, now) is None
    assert (
        executor_module._latest_applied_audit_for_asset(
            [
                "bad",
                {"asset": "climate", "result": "applied", "attempted_at": now.isoformat()},
                {"asset": "ev", "result": "rejected", "attempted_at": now.isoformat()},
                {"asset": "ev", "result": "applied", "attempted_at": "not-a-date"},
                {
                    "asset": "ev",
                    "result": "applied",
                    "attempted_at": (now - timedelta(minutes=10)).isoformat(),
                },
            ],
            ActionAsset.EV,
            now,
        )
        is None
    )

    no_target = Executor(FakeStore(), hass=FakeHass({"input_boolean.ev_start": "off"}), entry_data={})
    no_target.store.data["execution_audit"] = [
        {"attempted_at": now.isoformat(), "asset": "ev", "result": "applied", "post_state": {}}
    ]
    assert no_target._observed_conflict_reason(action, now) is None
    no_state = Executor(
        FakeStore(),
        hass=FakeHass({}),
        entry_data={CONF_EV_CHARGER: "input_boolean.ev_start"},
    )
    no_state.store.data["execution_audit"] = [
        {"attempted_at": now.isoformat(), "asset": "ev", "result": "applied", "post_state": {}}
    ]
    assert no_state._observed_conflict_reason(action, now) is None
    no_conflict = Executor(
        FakeStore(),
        hass=FakeHass({"input_boolean.ev_start": "on"}),
        entry_data={CONF_EV_CHARGER: "input_boolean.ev_start"},
    )
    no_conflict.store.data["execution_audit"] = [
        {"attempted_at": now.isoformat(), "asset": "ev", "result": "applied", "post_state": {}}
    ]
    assert no_conflict._observed_conflict_reason(action, now) is None


def test_executor_rejects_and_pauses_on_observed_conflict() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    store.data["execution_audit"] = [
        {
            "attempted_at": now.isoformat(),
            "asset": "ev",
            "kind": "ev_start",
            "result": "applied",
            "service_target": "input_boolean.ev_start",
            "desired_state": {},
            "post_state": {"input_boolean.ev_start": "on"},
        }
    ]
    hass = FakeHass({"input_boolean.ev_start": "off", "input_boolean.ev_stop": "on"})
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
    )

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["outcomes"][0].result == "rejected"
    assert store.data["outcomes"][0].reason == "external_ev_charging_conflict"
    assert store.data["control_pause"]["assets"] == ["ev"]


def test_executor_pauses_failed_adapter_results(monkeypatch: Any) -> None:
    now = datetime.now(UTC)

    class FailedEVAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_execute(self, action: Any) -> Any:
            return SimpleNamespace(
                applied=False,
                reason="ev_failed",
                pre_state={"ev_charger_entity": "off"},
                post_state={"ev_charger_entity": "on"},
                command_sent=True,
                rollback_succeeded=False,
            )

    class FailedHVACAdapter(_HVACAdapterDouble):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_execute(self, action: Any) -> Any:
            return SimpleNamespace(
                applied=False,
                reason="hvac_failed",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                rollback_succeeded=None,
                command_sent=False,
            )

    class FailedEnphaseAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_execute(self, action: Any, *, owned_baseline: str | None = None) -> Any:
            return SimpleNamespace(
                applied=False,
                reason="enphase_failed",
                pre_state={},
                post_state={},
                saved_profile=None,
                changed_profile_at=False,
                command_sent=True,
                rollback_succeeded=None,
            )

    monkeypatch.setattr(executor_module, "EVChargerAdapter", FailedEVAdapter)
    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FailedHVACAdapter)
    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", FailedEnphaseAdapter)

    cases = [
        (
            PlanAction(
                "ev",
                "plan-1",
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                ActionAsset.EV,
                ActionKind.EV_START,
                {},
                [],
                [],
                None,
                1.0,
            ),
            {
                "ev_charger_entity": "input_boolean.ev_start",
            },
            {"input_boolean.ev_start": "off", "input_boolean.ev_stop": "on"},
            "ev_failed",
        ),
        (
            PlanAction(
                "climate",
                "plan-1",
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                ActionAsset.DAIKIN,
                ActionKind.SET_HVAC,
                {"hvac_mode": "off"},
                [],
                [],
                None,
                1.0,
            ),
            {"daikin_climate_entity": "climate.daikin"},
            {"climate.daikin": "heat"},
            "hvac_failed",
        ),
        (
            PlanAction(
                "enphase",
                "plan-1",
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                ActionAsset.ENPHASE,
                ActionKind.SET_PROFILE,
                {"profile": "Self-Consumption"},
                [],
                [],
                1.0,
                1.0,
            ),
            {
                "enphase_profile_entity": "input_select.enphase",
                "enphase_profile_control_service": "input_select.select_option",
                "enphase_ai_profile": "AI Optimisation",
            },
            {"input_select.enphase": "AI Optimisation"},
            "enphase_failed",
        ),
    ]
    for action, entry_data, states, reason in cases:
        store = FakeStore()
        plan = EnergyPlan(
            "plan-1",
            now,
            24,
            5,
            "current",
            InputHealth.HEALTHY,
            PlannerMode.ACTIVE_HEALTHY,
            "test",
            1.0,
            None,
            [action],
            [],
        )
        control_option = {
            ActionAsset.EV: CONF_EV_CONTROL_ENABLED,
            ActionAsset.DAIKIN: CONF_CLIMATE_CONTROL_ENABLED,
            ActionAsset.ENPHASE: CONF_ENPHASE_CONTROL_ENABLED,
        }[action.asset]
        executor = Executor(
            store,
            hass=FakeHass(states),
            entry_data=entry_data,
            options={
                **DEFAULT_OPTIONS,
                "planner_enabled": True,
                "dry_run": False,
                control_option: True,
            },
        )
        _arm_store(store, executor)
        asyncio.run(executor.async_evaluate(plan, _context(now)))
        assert store.data["control_pause"]["reason"] == reason
        assert store.data["outcomes"][0].result == "failed"
        if action.asset == ActionAsset.EV:
            assert store.data["ownership"]["ev_smart_charging_state"] == {"ev_charger_entity": "off"}


@pytest.mark.parametrize("tentative", [False, True])
def test_executor_rejects_active_command_when_production_gate_not_armed(tentative) -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    store.data["production"] = {"armed": tentative}
    executor = Executor(
        store,
        options={**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False},
    )
    executor.operator_arm_confirmed = lambda: not tentative

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["outcomes"][0].result == "rejected"
    assert store.data["outcomes"][0].reason == "production_gate_not_armed"


def test_executor_control_gate_helpers_cover_pause_controls_and_daily_caps() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )

    assert _pause_rejection_reason({}, action, now) is None
    assert _pause_rejection_reason({"until": "bad"}, action, now) == "planner_paused"
    assert _pause_rejection_reason({"until": (now - timedelta(minutes=1)).isoformat()}, action, now) is None
    assert _pause_rejection_reason({"until": (now + timedelta(minutes=1)).isoformat()}, action, now) == "planner_paused"
    assert (
        _pause_rejection_reason({"until": (now + timedelta(minutes=1)).isoformat(), "assets": "ev"}, action, now)
        == "ev_control_paused"
    )
    assert (
        _pause_rejection_reason({"until": (now + timedelta(minutes=1)).isoformat(), "assets": ["daikin"]}, action, now)
        is None
    )
    assert (
        _pause_rejection_reason({"until": (now + timedelta(minutes=1)).isoformat(), "assets": 123}, action, now)
        == "planner_paused"
    )

    assert _device_control_disabled_reason(ActionAsset.EV, {}) == "ev_control_disabled"
    assert _device_control_disabled_reason(ActionAsset.DAIKIN, {}) == "climate_control_disabled"
    assert _device_control_disabled_reason(ActionAsset.ENPHASE, {}) == "enphase_control_disabled"
    assert _device_control_disabled_reason(ActionAsset.EV, {CONF_EV_CONTROL_ENABLED: "true"}) == ("ev_control_disabled")
    assert _device_control_disabled_reason(ActionAsset.EV, {CONF_EV_CONTROL_ENABLED: True}) is None

    audit = [
        "bad",
        {"asset": "daikin", "attempted_at": now.isoformat(), "result": "applied"},
        {"asset": "ev", "attempted_at": "bad", "result": "applied"},
        {"asset": "ev", "attempted_at": (now - timedelta(days=2)).isoformat(), "result": "applied"},
        {"asset": "ev", "attempted_at": now.isoformat(), "result": "rejected"},
        {"asset": "ev", "attempted_at": now.isoformat(), "result": "applied"},
        {"asset": "ev", "attempted_at": now.isoformat(), "result": "failed"},
        {"asset": "ev", "attempted_at": now.isoformat(), "result": "restored"},
    ]
    assert _daily_action_cap_reason(ActionAsset.EV, {CONF_MAX_DAILY_EV_ACTIONS: 0}, audit, now) is None
    assert _daily_action_cap_reason(ActionAsset.EV, {CONF_MAX_DAILY_EV_ACTIONS: 1}, "bad", now) is None
    assert _daily_action_cap_reason(ActionAsset.EV, {CONF_MAX_DAILY_EV_ACTIONS: 4}, audit, now) is None
    assert (
        _daily_action_cap_reason(ActionAsset.EV, {CONF_MAX_DAILY_EV_ACTIONS: 3}, audit, now)
        == "ev_daily_action_cap_reached"
    )
    assert (
        _daily_action_cap_reason(ActionAsset.DAIKIN, {CONF_MAX_DAILY_CLIMATE_ACTIONS: 1}, audit, now)
        == "climate_daily_action_cap_reached"
    )
    climate_audit = [
        {
            "asset": "daikin",
            "kind": "release_hvac",
            "attempted_at": now.isoformat(),
            "result": "restored",
        },
        {
            "asset": "daikin",
            "kind": "set_hvac",
            "attempted_at": now.isoformat(),
            "result": "applied",
        },
    ]
    assert (
        _daily_action_cap_reason(
            ActionAsset.DAIKIN,
            {CONF_MAX_DAILY_CLIMATE_ACTIONS: 2},
            climate_audit,
            now,
        )
        is None
    )
    assert (
        _daily_action_cap_reason(
            ActionAsset.DAIKIN,
            {CONF_MAX_DAILY_CLIMATE_ACTIONS: 1},
            climate_audit,
            now,
        )
        == "climate_daily_action_cap_reached"
    )
    assert _daily_action_cap_reason(ActionAsset.ENPHASE, {CONF_MAX_DAILY_ENPHASE_ACTIONS: 1}, audit, now) is None

    store = FakeStore()
    executor = Executor(store)
    assert executor._control_rejection_reason(action, now) == "production_gate_not_armed"
    store.data["control_pause"] = {"until": (now + timedelta(minutes=5)).isoformat(), "assets": ["all"]}
    assert executor._control_rejection_reason(action, now) == "planner_paused"
    store.data["control_pause"] = {}
    store.data["production"] = {}
    assert executor._control_rejection_reason(action, now) == "production_gate_not_armed"
    store.data["production"] = {"armed": True}
    assert executor._control_rejection_reason(action, now) == "production_evidence_contract_changed"
    executor.options = {
        CONF_BYPASS_SAFETY_GATES: True,
        CONF_EV_CONTROL_ENABLED: True,
    }
    assert executor._control_rejection_reason(action, now) == "production_evidence_contract_changed"
    executor.options = {}
    store.data["production"] = {"armed": "true"}
    assert executor._control_rejection_reason(action, now) == "production_gate_not_armed"
    store.data["production"] = {"armed": True}
    store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint({}, {})
    assert executor._control_rejection_reason(action, now) == "production_dry_run_evidence_incomplete"
    store.data["production"]["dry_run_ready_cycles"] = 3
    assert executor._control_rejection_reason(action, now) == "ev_control_disabled"
    executor.options = {CONF_EV_CONTROL_ENABLED: True}
    store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint({}, executor.options)
    assert executor._control_rejection_reason(action, now) is None
    executor.options = {CONF_EV_CONTROL_ENABLED: True, CONF_MAX_DAILY_EV_ACTIONS: 3}
    store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint({}, executor.options)
    store.data["execution_audit"] = audit
    assert executor._control_rejection_reason(action, now) == "ev_daily_action_cap_reached"


def test_executor_blocks_armed_control_when_entity_or_policy_contract_changes() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    entry_data = {CONF_EV_CHARGER: "button.ev_start"}
    options = {**DEFAULT_OPTIONS, CONF_EV_CONTROL_ENABLED: True}
    store = FakeStore()
    store.data["production"] = {
        "armed": True,
        "dry_run_ready_cycles": 3,
        "dry_run_evidence_fingerprint": production_evidence_fingerprint(entry_data, options),
    }
    executor = Executor(store, entry_data=entry_data, options=options)

    assert executor._control_rejection_reason(action, now) is None
    executor.options = {**options, CONF_DEFAULT_READY_BY: "23:45"}
    assert executor._control_rejection_reason(action, now) is None
    executor.entry_data = {CONF_EV_CHARGER: "button.ev_replaced"}
    assert executor._control_rejection_reason(action, now) == "production_evidence_contract_changed"
    executor.entry_data = entry_data
    executor.options = {**options, "command_rate_limit_seconds": 999}
    assert executor._control_rejection_reason(action, now) == "production_evidence_contract_changed"


def test_executor_ignores_malformed_command_rate_limit_timestamp() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    store.data["command_rate_limits"] = {"ev:ev_start": "not-a-date"}
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_start": "off",
            "input_boolean.ev_stop": "on",
        }
    )
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_COMMAND_RATE_LIMIT_SECONDS: 3600,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["outcomes"][0].result == "applied"
    assert store.data["outcomes"][0].reason == "input_boolean_turn_on_called"
    assert store.data["outcomes"][0].asset == "ev"
    assert store.data["outcomes"][0].kind == "ev_start"
    assert store.data["outcomes"][0].service_target == "input_boolean.ev_start"
    assert hass.states.values["input_boolean.ev_start"] == "on"


def test_executor_restore_ai_releases_enphase_ownership() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="enphase-restore",
        plan_id="plan-1",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.ENPHASE,
        kind=ActionKind.RESTORE_AI,
        desired_state={"profile": "AI Optimisation"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=0.0,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-1",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    store = FakeStore()
    store.data["ownership"] = {
        "enphase_profile": "AI Optimisation",
        "enphase_profile_changed_at": (now - timedelta(hours=1)).isoformat(),
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
    }
    hass = FakeHass({"input_select.enphase_profile": "Savings"})
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_ENPHASE_PROFILE: "input_select.enphase_profile",
            CONF_ENPHASE_PROFILE_CONTROL_SERVICE: "input_select.select_option",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_ENPHASE_CONTROL_ENABLED: True,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert hass.states.values["input_select.enphase_profile"] == "AI Optimisation"
    assert "enphase_profile" not in store.data["ownership"]
    assert "enphase_profile_changed_at" not in store.data["ownership"]
    assert store.data["ownership"]["ev_smart_charging_state"] == {
        CONF_EV_CHARGER: "off",
    }
    assert store.data["outcomes"][0].result == "applied"


def test_executor_returns_without_outcome_for_no_or_not_due_action() -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    executor = Executor(store)
    empty_plan = EnergyPlan(
        "plan-1", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1.0, None, [], []
    )
    future_action = PlanAction(
        action_id="future",
        plan_id="plan-1",
        execute_not_before=now + timedelta(hours=1),
        execute_not_after=now + timedelta(hours=2),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    future_plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [future_action],
        [],
    )

    asyncio.run(executor.async_evaluate(empty_plan))
    asyncio.run(executor.async_evaluate(future_plan))

    assert store.data["outcomes"] == []


@pytest.mark.parametrize(
    ("asset", "kind"),
    [(ActionAsset.EV, ActionKind.EV_START), (ActionAsset.DAIKIN, ActionKind.SET_HVAC)],
)
def test_executor_records_mode_rejections_without_hass(asset: ActionAsset, kind: ActionKind) -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        "ev",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        asset,
        kind,
        {
            "phase": "preconditioning",
            "period_start": now + timedelta(minutes=30),
            "period_end": now + timedelta(hours=2),
            "baseline_price": 0.10,
            "mode": "heat",
            "precondition_target": 23.0,
            "coast_target": 19.0,
        },
        [],
        [],
        None,
        1.0,
    )
    for mode, expected_result, expected_reason in [
        (PlannerMode.DRY_RUN, "skipped", "dry_run"),
        (PlannerMode.DISABLED, "rejected", "planner_disabled"),
        (PlannerMode.ACTIVE_DEGRADED, "rejected", "input_health_degraded"),
    ]:
        store = FakeStore()
        plan = EnergyPlan("plan-1", now, 24, 5, "current", InputHealth.HEALTHY, mode, "test", 1.0, None, [action], [])
        asyncio.run(Executor(store).async_evaluate(plan))
        assert store.data["outcomes"][0].result == expected_result
        assert store.data["outcomes"][0].reason == expected_reason


def test_executor_reports_dry_run_as_skipped_before_plan_violations() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        "restore",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.ENPHASE,
        ActionKind.RESTORE_AI,
        {"profile": "AI Optimisation"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1", now, 24, 5, "unsafe", InputHealth.UNSAFE, PlannerMode.DRY_RUN, "test", 0.0, None, [action], []
    )
    context = _context(now)
    context.input_health = InputHealth.UNSAFE
    context.slots[0].baseline_load_forecast_kw = 50.0
    store = FakeStore()
    executor = Executor(store, options={**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": True})

    asyncio.run(executor.async_evaluate(plan, context))

    assert len(store.data["outcomes"]) == 1
    assert store.data["outcomes"][0].result == OutcomeResult.SKIPPED
    assert store.data["outcomes"][0].reason == "dry_run"


def test_executor_applies_daikin_action_and_records_takeover(monkeypatch: object) -> None:
    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            self.persist_main_state: Any = None
            self.manual_override_check: Any = None
            self.persist_manual_supersession: Any = None
            self.zone_manual_override_check: Any = None
            self.persist_zone_supersession: Any = None
            self.persist_supersessions: Any = None
            self.set_turn_on_feedback: Any = None
            self.set_coupled_zone_feedback: Any = None
            self.set_pending_main_restore: Any = None
            self.set_pending_zone_restore: Any = None

        def set_main_state_persistence_callback(self, callback: Any) -> None:
            self.persist_main_state = callback

        def set_manual_override_check(self, callback: Any) -> None:
            self.manual_override_check = callback

        def set_manual_override_persistence_callback(self, callback: Any) -> None:
            self.persist_manual_supersession = callback

        def set_zone_manual_override_check(self, callback: Any) -> None:
            self.zone_manual_override_check = callback

        def set_zone_manual_override_persistence_callback(self, callback: Any) -> None:
            self.persist_zone_supersession = callback

        def set_manual_supersession_persistence_callback(self, callback: Any) -> None:
            self.persist_supersessions = callback

        def set_turn_on_feedback_callback(self, callback: Any) -> None:
            self.set_turn_on_feedback = callback

        def set_coupled_zone_feedback_callback(self, callback: Any) -> None:
            self.set_coupled_zone_feedback = callback

        def set_pending_main_restore_callback(self, callback: Any) -> None:
            self.set_pending_main_restore = callback

        def set_pending_zone_restore_callback(self, callback: Any) -> None:
            self.set_pending_zone_restore = callback

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, Any]]:
            return {"automation.hvac": "on"}, {
                "switch.zone": "off",
                "climate.zone_temperature": {"target_temperature": 21},
            }

        def main_takeover_snapshot(self) -> dict[str, Any]:
            return {"hvac_mode": "off", "target_temperature": 20}

        async def async_execute(self, action: PlanAction) -> object:
            assert self.manual_override_check() is False
            assert callable(self.persist_manual_supersession)
            assert self.zone_manual_override_check() == set()
            assert callable(self.persist_zone_supersession)
            assert callable(self.persist_supersessions)
            self.set_turn_on_feedback(True)
            assert executor.pending_hvac_desired_state["turn_on_feedback_expected"] is True
            self.set_turn_on_feedback(False)
            self.set_coupled_zone_feedback(
                "switch.zone",
                "on",
                "planner-context",
            )
            assert executor.pending_hvac_desired_state["coupled_zone_feedback_expected"] == {
                "actuator_entity_id": "switch.zone",
                "context_id": "planner-context",
                "state": "on",
            }
            self.set_coupled_zone_feedback(None, None, None)
            self.set_pending_main_restore({"hvac_mode": "off", "target_temperature": 20})
            assert executor.pending_hvac_desired_state["restore_main"] == {
                "hvac_mode": "off",
                "target_temperature": 20,
            }
            self.set_pending_zone_restore({"switch.zone": "off"})
            assert executor.pending_hvac_desired_state["restore_zones"] == {"switch.zone": "off"}
            assert store.data["ownership"]["climate_automations"] == {"automation.hvac": "on"}
            assert store.data["ownership"]["hvac_control"]["zone_states"] == {"switch.zone": "off"}
            assert store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 20
            assert store.flush_count >= 1
            await self.persist_main_state(
                {
                    "hvac_mode": "off",
                    "target_temperature": 20,
                    "rollback_hvac_mode_changed": True,
                    "rollback_active_hvac_mode": "cool",
                }
            )
            assert store.data["ownership"]["hvac_control"]["main_state"] == {
                "hvac_mode": "off",
                "target_temperature": 20,
                "rollback_hvac_mode_changed": True,
                "rollback_active_hvac_mode": "cool",
            }
            assert store.flush_count >= 2
            return type(
                "Result",
                (),
                {
                    "applied": True,
                    "reason": "hvac_set",
                    "pre_state": {"climate.daikin": "off"},
                    "post_state": {"climate.daikin": "heat"},
                    "saved_automation_states": {"automation.hvac": "on"},
                    "saved_zone_states": {"switch.zone": "off"},
                    "saved_main_state": {},
                    "confirmed_zone_intent": None,
                    "rollback_succeeded": None,
                    "command_sent": False,
                },
            )()

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {
            "phase": "preconditioning",
            "period_start": now + timedelta(minutes=30),
            "period_end": now + timedelta(hours=2),
            "baseline_price": 0.2,
            "mode": "heat",
            "precondition_target": 23.0,
            "coast_target": 19.0,
            "projected_precondition_end_temperature": 21.0,
            "enable_zones": True,
        },
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "off"}),
        entry_data={"daikin_climate_entity": "climate.daikin"},
        options={CONF_CLIMATE_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan))

    assert store.data["outcomes"][0].result == "applied"
    assert store.data["ownership"]["climate_automations"] == {"automation.hvac": "on"}
    assert store.data["ownership"]["hvac_control"]["phase"] == "preconditioning"
    assert store.data["ownership"]["hvac_control"]["coast_target"] == 19.0
    assert store.data["ownership"]["hvac_control"]["projected_precondition_end_temperature"] == 21.0
    assert store.data["ownership"]["hvac_control"]["zone_states"] == {"switch.zone": "off"}
    assert store.data["ownership"]["hvac_control"]["main_state"]["target_temperature"] == 20
    assert store.data["ownership"]["hvac_control"]["main_state_committed"] is True
    assert "planner_hvac_action_expires_at" in store.data["ownership"]
    assert store.flush_count == 2

    takeover_started_at = store.data["ownership"]["planner_takeover_started_at"]
    peak_action = replace(
        action,
        action_id="hvac-peak",
        desired_state={**action.desired_state, "phase": "peak_coast", "coast_target": 19.0},
    )
    asyncio.run(executor.async_evaluate(replace(plan, actions=[peak_action])))

    assert store.data["ownership"]["planner_takeover_started_at"] == takeover_started_at
    assert store.flush_count == 4

    # A new executor after restart must restore the original main baseline,
    # not the setpoint from the later coast command.
    restored_main = []

    async def restore(self: Any, automations: Any, zones: Any, main: Any) -> Any:
        from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult

        restored_main.append(main)
        return HVACCommandResult(True, "hvac_control_released", {}, {}, {}, rollback_succeeded=True)

    monkeypatch.setattr(FakeDaikinAdapter, "async_restore", restore)
    restarted = Executor(store, hass=executor.hass, entry_data=executor.entry_data, options=executor.options)
    asyncio.run(restarted.async_release_hvac_control("cycle_ended"))
    assert restored_main[0]["target_temperature"] == 20
    assert restored_main[0]["hvac_mode"] == "off"
    assert "hvac_control" not in store.data["ownership"]


@pytest.mark.parametrize("synchronize_zone_temperatures", [False, True])
def test_executor_rechecks_climate_rollback_capability_before_mutation(
    monkeypatch: object,
    synchronize_zone_temperatures: bool,
) -> None:
    class UnexpectedAdapter(_HVACAdapterDouble):
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("adapter must not be constructed")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", UnexpectedAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac-race",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "heat", "target_temperature": 21},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    hass = FakeHass({"climate.daikin": FakeState("off", {})})
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={
            CONF_CLIMATE_CONTROL_ENABLED: True,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: synchronize_zone_temperatures,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan))

    assert store.data["outcomes"][-1].result == OutcomeResult.REJECTED
    assert store.data["outcomes"][-1].reason == "main_climate_target_unavailable"
    assert store.data["ownership"] == {}
    assert store.data.get("control_pause", {}) == {}
    assert hass.services.calls == []


def test_executor_marks_only_an_active_hvac_transaction_as_manual() -> None:
    executor = Executor(FakeStore())

    assert executor.mark_pending_hvac_manual_override() is False
    assert executor.mark_pending_hvac_zone_manual_override("switch.zone") is False
    assert executor.mark_pending_hvac_zone_manual_override("") is False
    executor.pending_hvac_desired_state = {"target_temperature": 21}

    assert executor.mark_pending_hvac_manual_override() is True
    assert executor.mark_pending_hvac_zone_manual_override("switch.zone") is True
    assert executor.mark_pending_hvac_zone_manual_override("switch.zone") is True
    assert executor.pending_hvac_desired_state == {
        "target_temperature": 21,
        "manual_override_detected": True,
        "manual_zone_entity_ids": ["switch.zone"],
    }


def test_executor_flushes_manual_main_supersession_without_losing_subordinates() -> None:
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "main_state_committed": True,
            "zone_states": {"switch.zone": "off"},
        },
    }
    executor = Executor(store)

    asyncio.run(executor._async_persist_provisional_hvac_manual_supersession())

    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {"zone_states": {"switch.zone": "off"}},
    }
    assert store.flush_count == 1


def test_executor_flushes_manual_zone_supersession_without_losing_other_evidence() -> None:
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "zone_states": {
                "climate.manual_zone": {"target_temperature": 22},
                "switch.other_zone": "off",
            },
        },
    }
    executor = Executor(store)

    asyncio.run(executor._async_persist_provisional_hvac_zone_supersession({"climate.manual_zone"}))

    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "zone_states": {"switch.other_zone": "off"},
        },
    }
    assert store.flush_count == 1


def test_executor_marks_away_off_without_taking_zone_ownership(
    monkeypatch: object,
) -> None:
    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, str]]:
            return {"automation.hvac": "on"}, {"switch.zone": "off"}

        async def async_execute(self, action: PlanAction) -> object:
            if action.desired_state == {"hvac_mode": "off"}:
                saved_zone_states: dict[str, str] = {}
                post_state = {
                    "climate.daikin": "off",
                    "switch.zone": "off",
                }
            else:
                # The away-off phase already created an empty zone ownership
                # map. A later phase must merge this newly acquired baseline
                # before the adapter can mutate the zone.
                assert store.data["ownership"]["hvac_control"]["zone_states"] == {"switch.zone": "off"}
                saved_zone_states = {"switch.zone": "off"}
                post_state = {
                    "climate.daikin": "heat",
                    "switch.zone": "on",
                }
            return SimpleNamespace(
                applied=True,
                reason="hvac_action_applied",
                pre_state={"climate.daikin": "heat", "switch.zone": "off"},
                post_state=post_state,
                saved_automation_states={"automation.hvac": "on"},
                saved_zone_states=saved_zone_states,
                saved_main_state={},
                confirmed_zone_intent=None,
                rollback_succeeded=None,
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac-away",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "off"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "heat"}),
        entry_data={"daikin_climate_entity": "climate.daikin"},
        options={CONF_CLIMATE_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan))

    away_control = store.data["ownership"]["hvac_control"]
    assert away_control["zone_states"] == {}
    assert away_control["phase"] == "away_off"
    assert isinstance(away_control["started_at"], datetime)

    precondition_action = replace(
        action,
        action_id="hvac-precondition",
        desired_state={
            "hvac_mode": "heat",
            "target_temperature": 23,
            "enable_zones": True,
        },
    )
    asyncio.run(
        executor.async_evaluate(
            replace(plan, actions=[precondition_action]),
        )
    )

    assert store.data["ownership"]["hvac_control"]["zone_states"] == {
        "switch.zone": "off",
    }


@pytest.mark.parametrize(
    ("command_sent", "expected_result"),
    [(False, OutcomeResult.SKIPPED), (True, OutcomeResult.APPLIED)],
)
def test_persisted_preconditioning_accounts_for_commands_after_limits(
    monkeypatch: object,
    command_sent: bool,
    expected_result: OutcomeResult,
) -> None:
    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, str]]:
            return {"automation.hvac": "off"}, {"switch.zone": "on"}

        async def async_execute(self, action: PlanAction) -> object:
            return SimpleNamespace(
                applied=True,
                reason="already_in_desired_hvac_state",
                pre_state={"climate.daikin": "heat"},
                post_state={"climate.daikin": "heat"},
                saved_automation_states={"automation.hvac": "off"},
                saved_zone_states={"switch.zone": "on"},
                command_sent=command_sent,
                saved_main_state={},
                confirmed_zone_intent=None,
                rollback_succeeded=None,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    now = datetime.now(UTC)
    period_start = now + timedelta(minutes=30)
    period_end = now + timedelta(hours=2)
    precondition_end = period_start
    action = PlanAction(
        "hvac-preconditioning",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {
            "phase": "preconditioning",
            "mode": "heat",
            "hvac_mode": "heat",
            "period_start": period_start,
            "period_end": period_end,
            "precondition_end": precondition_end,
            "target_temperature": 23.0,
            "precondition_min_price_delta": 0.20,
            "suppression_min_price_delta": 0.15,
            "enable_zones": True,
            "suppress_automations": True,
        },
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_CLIMATE_CONTROL_ENABLED: True,
        CONF_COMMAND_RATE_LIMIT_SECONDS: 3600,
        CONF_MAX_DAILY_CLIMATE_ACTIONS: 1,
    }
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "phase": "preconditioning",
            "mode": "heat",
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "precondition_end": precondition_end.isoformat(),
            "zone_states": {"switch.zone": "off"},
        },
        "planner_takeover_started_at": now - timedelta(minutes=1),
    }
    store.data["command_rate_limits"] = {"daikin:set_hvac": now}
    store.data["execution_audit"] = [
        {
            "asset": "daikin",
            "attempted_at": now,
            "result": "applied",
        }
    ]
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "heat"}),
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options=options,
    )
    _arm_store(store, executor)
    context = _context(now)
    context.current_hvac_temperature_c = 21
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 23
    context.hvac_control = {
        "phase": "preconditioning",
        "mode": "heat",
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "precondition_end": precondition_end.isoformat(),
    }

    asyncio.run(executor.async_evaluate(plan, context))

    assert store.data["outcomes"][-1].result == expected_result
    assert store.data["outcomes"][-1].reason == "already_in_desired_hvac_state"
    assert store.data["ownership"]["hvac_control"]["precondition_min_price_delta"] == 0.20
    assert store.data["ownership"]["hvac_control"]["suppression_min_price_delta"] == 0.15


@pytest.mark.parametrize(
    ("optional_hooks", "stale_at"),
    [
        (True, None),
        (False, None),
        (True, "before_persistence"),
        (True, "after_persistence"),
    ],
)
def test_executor_clears_provisional_hvac_ownership_after_successful_rollback(
    monkeypatch: object,
    optional_hooks: bool,
    stale_at: str | None,
) -> None:
    executed = []

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, str]]:
            return {"automation.hvac": "on"}, {"switch.zone": "off"}

        async def async_execute(self, action: PlanAction) -> object:
            executed.append(action)
            assert "hvac_control" in store.data["ownership"]
            return SimpleNamespace(
                applied=False,
                reason="hvac_control_service_failed",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                rollback_succeeded=True,
                saved_main_state={},
                command_sent=False,
            )

    if not optional_hooks:
        FakeDaikinAdapter.set_zone_control_context = None
        FakeDaikinAdapter.set_abort_main_state = None
        FakeDaikinAdapter.set_command_callback = None

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"phase": "preconditioning", "mode": "heat", "target_temperature": 23.0},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    store.data["ownership"] = {"enphase_profile": "AI Optimisation"}
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "off"}),
        entry_data={"daikin_climate_entity": "climate.daikin"},
        options={CONF_CLIMATE_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)

    def plan_is_current() -> bool:
        return stale_at == "after_persistence" and store.flush_count == 0

    asyncio.run(executor.async_evaluate(plan, plan_is_current=plan_is_current if stale_at else None))

    assert store.data["ownership"] == {"enphase_profile": "AI Optimisation"}
    if stale_at:
        assert executed == []
        assert not store.data.get("command_rate_limits")
        assert not store.data.get("control_pause")
        assert store.data["outcomes"][0].result == OutcomeResult.REJECTED
        assert store.data["outcomes"][0].reason == "plan_superseded_before_dispatch"
    else:
        assert executed == [action]
        assert store.data["outcomes"][0].reason == "hvac_control_service_failed"


@pytest.mark.parametrize("manual_supersession", [True, False])
def test_hvac_acquisition_exception_persists_inflight_manual_supersession(
    monkeypatch: object,
    manual_supersession: bool,
) -> None:
    class RaisingDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, Any]]:
            return {}, {
                "climate.bedrooms": {"target_temperature": 21},
                "switch.living": "off",
            }

        def main_takeover_snapshot(self) -> dict[str, Any]:
            return {"hvac_mode": "off", "target_temperature": 20}

        async def async_execute(self, action: PlanAction) -> object:
            if manual_supersession:
                assert executor.mark_pending_hvac_manual_override() is True
                assert executor.mark_pending_hvac_zone_manual_override("climate.bedrooms") is True
            raise RuntimeError("unexpected adapter failure")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", RaisingDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {
            "phase": "preconditioning",
            "hvac_mode": "heat",
            "target_temperature": 23.0,
            "enable_zones": True,
            "configured_zones_only": True,
        },
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "off"}),
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={CONF_CLIMATE_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)

    with pytest.raises(RuntimeError, match="unexpected adapter failure"):
        asyncio.run(executor.async_evaluate(plan))

    hvac_control = store.data["ownership"]["hvac_control"]
    assert ("main_state" not in hvac_control) is manual_supersession
    assert hvac_control["zone_states"] == {
        "switch.living": "off",
        **({} if manual_supersession else {"climate.bedrooms": {"target_temperature": 21}}),
    }
    assert store.flush_count == (2 if manual_supersession else 1)


@pytest.mark.parametrize(("rollback_succeeded", "queued_handoff"), [(True, False), (False, False), (True, True)])
def test_executor_does_not_reintroduce_inherited_manual_state_after_rollback(
    monkeypatch: object,
    rollback_succeeded: bool,
    queued_handoff: bool,
) -> None:
    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            self.persist_zone_supersession: Any = None

        def set_zone_manual_override_persistence_callback(
            self,
            callback: Any,
        ) -> None:
            self.persist_zone_supersession = callback

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, Any]]:
            return {}, {}

        async def async_execute(self, action: PlanAction) -> object:
            assert executor.mark_pending_hvac_manual_override() is True
            assert executor.mark_pending_hvac_zone_manual_override("climate.manual_zone") is True
            if queued_handoff:
                executor.hvac_command_guard = lambda: False
            await self.persist_zone_supersession({"climate.manual_zone"})
            return SimpleNamespace(
                applied=False,
                reason="manual_hvac_override_detected",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={
                    "climate.manual_zone": {"target_temperature": 20},
                },
                rollback_succeeded=rollback_succeeded,
                saved_main_state={},
                command_sent=queued_handoff,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {
            "phase": "preconditioning",
            "target_temperature": 23.0,
            "enable_zones": True,
            "configured_zones_only": True,
            **({"zone_control_blocked": True} if queued_handoff else {}),
        },
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "phase": "preconditioning",
            "main_state": {},
            "zone_states": {
                "climate.manual_zone": {"target_temperature": 20},
                "switch.other_zone": "off",
            },
        },
    }
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "heat"}),
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={CONF_CLIMATE_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan))

    assert store.data["ownership"]["hvac_control"]["zone_states"] == {"switch.other_zone": "off"}
    assert "main_state" not in store.data["ownership"]["hvac_control"]
    if not rollback_succeeded:
        assert store.data["ownership"]["hvac_control"]["required_evidence_lost"] == "hvac_acquisition_rollback_failed"
    assert store.data["outcomes"][0].reason == "manual_hvac_override_detected"


def test_hvac_specific_release_restores_zones_without_touching_other_assets(monkeypatch: object) -> None:
    restored: list[tuple[dict[str, str], dict[str, str]]] = []

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            automations: dict[str, str],
            zones: dict[str, str],
        ) -> object:
            restored.append((dict(automations), dict(zones)))
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_control_released",
                pre_state={"switch.zone": "on"},
                post_state={"switch.zone": "off"},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {"zone_states": {"switch.zone": "off"}, "phase": "peak_coast"},
        "ev_smart_charging_state": {"switch.ev": "off"},
        "enphase_profile": "AI Optimisation",
        "manual_hvac_override_expires_at": None,
    }

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_release_hvac_control("manual"))

    assert outcome.result == OutcomeResult.RESTORED
    assert restored == [({"automation.hvac": "on"}, {"switch.zone": "off"})]
    assert store.data["ownership"] == {
        "ev_smart_charging_state": {"switch.ev": "off"},
        "enphase_profile": "AI Optimisation",
        "manual_hvac_override_expires_at": None,
    }


def test_hvac_specific_release_restores_persisted_main_state(monkeypatch: object) -> None:
    restored: list[tuple[dict[str, str], dict[str, Any], dict[str, Any]]] = []

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            automations: dict[str, str],
            zones: dict[str, Any],
            main_state: dict[str, Any],
        ) -> object:
            restored.append((dict(automations), dict(zones), dict(main_state)))
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_control_released",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {"switch.zone": "off"},
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "required_evidence_lost": "hvac_acquisition_rollback_failed",
        },
    }

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_release_hvac_control("retry"))

    assert outcome.result == OutcomeResult.RESTORED
    assert restored == [
        (
            {"automation.hvac": "on"},
            {"switch.zone": "off"},
            {"hvac_mode": "off", "target_temperature": 20},
        )
    ]
    assert store.data["ownership"] == {}


def test_hvac_specific_release_retains_unresolved_main_state(monkeypatch: object) -> None:
    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            automations: dict[str, str],
            zones: dict[str, Any],
            main_state: dict[str, Any],
        ) -> object:
            return SimpleNamespace(
                applied=False,
                rollback_succeeded=False,
                reason="hvac_release_failed",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state=main_state,
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    saved_main_state = {"hvac_mode": "off", "target_temperature": 20}
    store = FakeStore()
    store.data["ownership"] = {
        "hvac_control": {
            "zone_states": {},
            "main_state": saved_main_state,
        },
    }

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_release_hvac_control("retry"))

    assert outcome.result == OutcomeResult.FAILED
    assert store.data["ownership"]["hvac_control"] == {
        "zone_states": {},
        "main_state": saved_main_state,
        "required_evidence_lost": "hvac_release_failed",
    }


def test_manual_hvac_release_preserves_changed_zone_target(monkeypatch: object) -> None:
    restored: list[dict[str, Any]] = []

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            automations: dict[str, str],
            zones: dict[str, Any],
        ) -> object:
            assert "climate.bedrooms" not in store.data["ownership"]["hvac_control"]["zone_states"]
            assert store.flush_count == 1
            restored.append(dict(zones))
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_control_released",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {
                "climate.bedrooms": {"target_temperature": 21},
                "switch.living": "off",
            },
            "phase": "peak_coast",
        },
    }

    outcome = asyncio.run(
        Executor(store, hass=FakeHass()).async_release_hvac_control(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.bedrooms",
        )
    )

    assert outcome.result == OutcomeResult.RESTORED
    assert restored == [{"switch.living": "off"}]
    assert store.data["ownership"] == {}

    class FailingDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, *args: object) -> object:
            assert "climate.bedrooms" not in failed_store.data["ownership"]["hvac_control"]["zone_states"]
            assert failed_store.flush_count == 1
            raise RuntimeError("restore failed")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FailingDaikinAdapter)
    failed_store = FakeStore()
    failed_store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {"climate.bedrooms": {"target_temperature": 21}},
            "phase": "peak_coast",
        },
    }

    failed = asyncio.run(
        Executor(failed_store, hass=FakeHass()).async_release_hvac_control(
            "climate_zone_changed",
            preserve_zone_entity_id="climate.bedrooms",
        )
    )

    assert failed.result == OutcomeResult.FAILED
    assert failed_store.data["ownership"]["hvac_control"]["zone_states"] == {}


def test_manual_hvac_release_preserves_changed_main_state(monkeypatch: object) -> None:
    restored: list[tuple[dict[str, str], dict[str, Any]]] = []

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            automations: dict[str, str],
            zones: dict[str, Any],
        ) -> object:
            assert "main_state" not in store.data["ownership"]["hvac_control"]
            assert "command_confirmation" not in store.data["ownership"]["hvac_control"]
            assert store.flush_count == 1
            restored.append((dict(automations), dict(zones)))
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_control_released",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {"switch.zone": "off"},
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "command_confirmation": {"entity_id": "climate.daikin"},
            "required_evidence_lost": "hvac_acquisition_rollback_failed",
        },
    }

    outcome = asyncio.run(
        Executor(store, hass=FakeHass(), entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"}).async_release_hvac_control(
            "daikin_state_changed",
            preserve_main_state=True,
        )
    )

    assert outcome.result == OutcomeResult.RESTORED
    assert restored == [({"automation.hvac": "on"}, {"switch.zone": "off"})]
    assert store.data["ownership"] == {}


def test_hvac_release_exception_does_not_reintroduce_inflight_manual_changes(
    monkeypatch: object,
) -> None:
    class RaisingDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, *args: object) -> object:
            assert executor.mark_pending_hvac_manual_override() is True
            assert executor.mark_pending_hvac_zone_manual_override("climate.bedrooms") is True
            raise RuntimeError("unexpected adapter failure")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", RaisingDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {
                "climate.bedrooms": {"target_temperature": 21},
                "switch.living": "off",
            },
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "phase": "peak_coast",
        },
    }
    executor = Executor(store, hass=FakeHass())

    outcome = asyncio.run(executor.async_release_hvac_control("retry"))

    assert outcome.result == OutcomeResult.FAILED
    assert store.flush_count == 1
    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {"switch.living": "off"},
            "phase": "peak_coast",
            "required_evidence_lost": "hvac_release_failed",
        },
    }


def test_planned_hvac_release_bypasses_normal_execution_gates() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac-release",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.RELEASE_HVAC,
        {"release_reason": "comfort", "released_until": now + timedelta(hours=1)},
        [],
        [],
        0.0,
        1.0,
    )
    competing_action = PlanAction(
        "ev-start",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.EV,
        ActionKind.EV_START,
        {},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "unsafe",
        InputHealth.UNSAFE,
        PlannerMode.DRY_RUN,
        "test",
        0.0,
        None,
        [competing_action, action],
        [],
    )
    executor = Executor(FakeStore())
    releases: list[tuple[str, str, object]] = []

    async def release(reason: str, *, plan_id: str, action: object) -> object:
        releases.append((reason, plan_id, action))
        return SimpleNamespace()

    executor.async_release_hvac_control = release

    consumed_action = asyncio.run(executor.async_evaluate(plan))

    assert releases == [("comfort", "plan-1", action)]
    assert consumed_action is action


@pytest.mark.parametrize(("live_dry", "cancelled_audit"), [(False, False), (True, False), (True, True)])
def test_blocked_owned_hvac_continuation_releases_before_competing_action(
    monkeypatch: pytest.MonkeyPatch,
    live_dry: bool,
    cancelled_audit: bool,
) -> None:
    now = datetime.now(UTC)
    competing_action = PlanAction(
        "ev-start",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.EV,
        ActionKind.EV_START,
        {},
        [],
        [],
        None,
        1.0,
    )
    continuation = PlanAction(
        "hvac-peak",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"phase": "peak_coast", "hvac_mode": "heat", "target_temperature": 19.0},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [competing_action, continuation],
        [],
    )
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": {"phase": "preconditioning"}}
    head, zone = "climate.daikin", "climate.bedroom"
    hass = FakeHass(
        {
            head: FakeState("dry" if live_dry else "heat", {"temperature": 21}),
            zone: FakeState("dry", {"zone_id": 0}) if live_dry else FakeState("heat", {"temperature": 21}),
        }
    )
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True,
        },
    )
    dry_transitions: list[bool] = []
    executor.log_dry_takeover_transition = dry_transitions.append
    releases: list[tuple[str, str]] = []
    interruption = asyncio.CancelledError()
    release_error = OSError("could not save release ownership")

    async def cancel_audit(outcome: Any) -> None:
        assert outcome.capability_issues == [HVAC_DRY_ZONE_TARGETS_ABSENT]
        raise interruption

    async def release(reason: str, *, plan_id: str) -> object:
        releases.append((reason, plan_id))
        if cancelled_audit:
            raise release_error
        return SimpleNamespace()

    executor.async_release_hvac_control = release

    if cancelled_audit:
        monkeypatch.setattr(store, "async_add_outcome", cancel_audit)
        with pytest.raises(asyncio.CancelledError) as caught:
            asyncio.run(executor.async_evaluate(plan))
        assert caught.value is interruption
        assert caught.value.__cause__ is release_error
        assert releases == [("hvac_continuation_blocked_production_gate_not_armed", "plan-1")]
        assert dry_transitions == [True]
        return

    consumed_action = asyncio.run(executor.async_evaluate(plan))
    assert releases == [("hvac_continuation_blocked_production_gate_not_armed", "plan-1")]
    assert consumed_action is continuation
    if live_dry:
        (refusal,) = store.data["outcomes"]
        assert refusal.action_id == continuation.action_id
        assert refusal.result == OutcomeResult.REJECTED
        assert refusal.capability_issues == [HVAC_DRY_ZONE_TARGETS_ABSENT]
        assert refusal.command_sent is False
        assert dry_transitions == [True]
    else:
        assert store.data["outcomes"] == []
        assert dry_transitions == [False]


@pytest.mark.parametrize(
    "prior_work",
    [
        "ev_safety_stop",
        "ev_safety_before_export",
        "continuation_audit",
        "capability_check",
    ],
)
def test_manual_hvac_handoff_blocks_stale_plan_after_an_await(monkeypatch, prior_work):
    now = datetime.now(UTC)
    ev_safety = prior_work in {"ev_safety_stop", "ev_safety_before_export"}
    kind = ActionKind.RELEASE_HVAC if ev_safety else ActionKind.SET_HVAC
    desired = {"phase": "peak_coast"} if prior_work == "continuation_audit" else {"hvac_mode": "off"}
    hvac = PlanAction(
        "hvac", "plan", now, now + timedelta(minutes=1), ActionAsset.DAIKIN, kind, desired, [], [], None, 1.0
    )
    safety = replace(hvac, action_id="ev-safety", asset=ActionAsset.EV, kind=ActionKind.EV_STOP)
    plan = EnergyPlan(
        "plan", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1.0, None, [hvac], []
    )
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": {"main_state": {"hvac_mode": "heat"}}}
    executor = Executor(store, hass=FakeHass({"climate.daikin": "off"}), options={"dry_run": False})
    executor._rejection_reason = lambda _plan: None
    executor._control_rejection_reason = lambda *_: (
        "production_gate_not_armed" if prior_work == "continuation_audit" else None
    )

    async def accept_manual_edit(*_args, **_kwargs):
        await asyncio.sleep(0)
        executor.hvac_command_guard = lambda: False

    async def unexpected_release(*_args, **_kwargs):
        pytest.fail("A stale plan must leave HVAC release to the manual handoff")

    executor.async_release_hvac_control = unexpected_release
    if ev_safety:
        export = replace(hvac, action_id="export", asset=ActionAsset.ENPHASE_EXPORT_LIMIT)
        export_actions = []

        async def execute_export(action, *_args, **_kwargs):
            export_actions.append(action)

        executor.async_execute_export_limit = execute_export
        if prior_work == "ev_safety_stop":
            plan.actions.append(export)
        else:
            plan.actions.insert(0, export)
        evaluate = executor.async_evaluate
        executor._owned_ev_safety_stop = lambda *_: safety

        async def evaluate_mixed_plan(candidate, context=None, **kwargs):
            if candidate.next_action is safety:
                await accept_manual_edit()
                return None
            return await evaluate(candidate, context, **kwargs)

        executor.async_evaluate = evaluate_mixed_plan
    elif prior_work == "continuation_audit":
        executor._async_reject_live_dry_takeover = accept_manual_edit
    else:
        executor._async_notify_ev_infeasible = accept_manual_edit
        monkeypatch.setattr(
            executor_module,
            "CapabilityDiscovery",
            lambda *args, **kwargs: SimpleNamespace(
                dry_takeover_issues=lambda: [],
                inspect=lambda: SimpleNamespace(for_asset=lambda _asset: SimpleNamespace(issues=[])),
            ),
        )

        def unexpected_adapter(*_args, **_kwargs):
            pytest.fail("A stale plan must leave HVAC dispatch to the manual handoff")

        monkeypatch.setattr(executor_module, "DaikinHVACAdapter", unexpected_adapter)

    asyncio.run(executor.async_evaluate(plan))
    assert not executor.hvac_command_guard()
    if ev_safety:
        assert export_actions == ([export] if prior_work == "ev_safety_before_export" else [])


def test_hvac_release_handles_no_hass_exception_partial_retry_and_hold(monkeypatch: object) -> None:
    empty = FakeStore()
    empty_release = asyncio.run(Executor(empty).async_release_hvac_control("empty"))
    assert empty_release.result == OutcomeResult.SKIPPED
    assert empty_release.reason == "already_released_hvac_control"
    assert (
        _daily_action_cap_reason(
            ActionAsset.DAIKIN,
            {CONF_MAX_DAILY_CLIMATE_ACTIONS: 1},
            [
                {
                    "asset": empty_release.asset,
                    "kind": empty_release.kind,
                    "attempted_at": empty_release.attempted_at,
                    "result": empty_release.result,
                }
            ],
            empty_release.attempted_at,
        )
        is None
    )

    class RaisingAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, states: dict[str, str]) -> object:
            raise RuntimeError("restore failed")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", RaisingAdapter)
    unowned_store = FakeStore()
    unowned = asyncio.run(Executor(unowned_store, hass=FakeHass()).async_release_hvac_control("no_ownership"))
    assert unowned.result == OutcomeResult.SKIPPED
    assert unowned.reason == "already_released_hvac_control"

    no_hass_store = FakeStore()
    no_hass_store.data["ownership"] = {"climate_automations": {"automation.hvac": "on"}}
    no_hass = asyncio.run(Executor(no_hass_store).async_release_hvac_control("no_hass"))
    assert no_hass.result == OutcomeResult.FAILED
    assert no_hass_store.data["ownership"]["climate_automations"] == {"automation.hvac": "on"}

    failed_store = FakeStore()
    failed_store.data["ownership"] = {"climate_automations": {"automation.hvac": "on"}}
    failed = asyncio.run(Executor(failed_store, hass=FakeHass()).async_release_hvac_control("manual"))
    assert failed.result == OutcomeResult.FAILED
    assert failed_store.data["ownership"]["climate_automations"] == {"automation.hvac": "on"}
    assert failed_store.data["ownership"]["hvac_control"]["required_evidence_lost"] == "hvac_release_failed"

    class PartialAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, automations: dict[str, str], zones: dict[str, str]) -> object:
            return SimpleNamespace(
                applied=False,
                rollback_succeeded=False,
                reason="hvac_release_failed",
                pre_state={},
                post_state={},
                saved_automation_states={"automation.hvac": "on"},
                saved_zone_states={"switch.zone": "off"},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", PartialAdapter)
    partial_store = FakeStore()
    partial_store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {"zone_states": {"switch.zone": "off"}},
    }
    failed_hold_until = datetime.now(UTC) + timedelta(hours=1)
    partial_action = SimpleNamespace(
        action_id="partial-release",
        desired_state={"released_until": failed_hold_until},
    )
    partial = asyncio.run(
        Executor(partial_store, hass=FakeHass()).async_release_hvac_control(
            "comfort",
            action=partial_action,
        )
    )
    assert partial.result == OutcomeResult.FAILED
    assert partial_store.data["ownership"]["hvac_control"]["zone_states"] == {"switch.zone": "off"}
    assert partial_store.data["ownership"]["hvac_control"]["required_evidence_lost"] == "hvac_release_failed"
    assert partial_store.data["ownership"]["hvac_release_hold_until"] == failed_hold_until

    class SuccessfulAdapter(PartialAdapter):
        async def async_restore(self, automations: dict[str, str], zones: dict[str, str]) -> object:
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_control_released",
                pre_state={},
                post_state={},
                saved_automation_states={},
                saved_zone_states={},
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", SuccessfulAdapter)
    retried = asyncio.run(Executor(partial_store, hass=FakeHass()).async_release_hvac_control("retry"))
    assert retried.result == OutcomeResult.RESTORED
    assert partial_store.data["ownership"] == {"hvac_release_hold_until": failed_hold_until}

    held_store = FakeStore()
    held_store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {"zone_states": {"switch.zone": "off"}},
    }
    hold_until = datetime.now(UTC) + timedelta(hours=1)
    release_action = SimpleNamespace(
        action_id="release",
        desired_state={"released_until": hold_until},
    )
    held = asyncio.run(
        Executor(held_store, hass=FakeHass()).async_release_hvac_control("comfort", action=release_action)
    )
    assert held.result == OutcomeResult.RESTORED
    assert held_store.data["ownership"] == {"hvac_release_hold_until": hold_until}


def test_executor_retains_failed_hvac_rollback_for_later_restore(monkeypatch: object) -> None:
    restored_states: list[tuple[dict[str, str], dict[str, str], dict[str, Any]]] = []

    class TransactionalDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        def takeover_snapshot(self) -> tuple[dict[str, str], dict[str, str]]:
            return (
                {
                    "automation.hvac": "on",
                    "automation.already_restored": "on",
                },
                {
                    "switch.zone": "off",
                    "switch.already_restored": "off",
                },
            )

        def main_takeover_snapshot(self) -> dict[str, Any]:
            return {"hvac_mode": "heat", "target_temperature": 20}

        async def async_execute(self, action: PlanAction) -> object:
            return SimpleNamespace(
                applied=False,
                reason="hvac_acquisition_rollback_failed",
                pre_state={"automation.hvac": "on"},
                post_state={"automation.hvac": "off"},
                saved_automation_states={"automation.hvac": "on"},
                saved_zone_states={"switch.zone": "off"},
                saved_main_state={"hvac_mode": "heat", "target_temperature": 20},
                rollback_succeeded=False,
                command_sent=False,
            )

        async def async_restore(
            self,
            states: dict[str, str],
            zones: dict[str, str],
            main_state: dict[str, Any],
        ) -> object:
            restored_states.append((dict(states), dict(zones), dict(main_state)))
            return SimpleNamespace(
                applied=True,
                rollback_succeeded=True,
                reason="hvac_automation_state_restored",
                pre_state={"automation.hvac": "off"},
                post_state={"automation.hvac": "on"},
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", TransactionalDaikinAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac-rollback",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "cool"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "heat"}),
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={**DEFAULT_OPTIONS, CONF_CLIMATE_CONTROL_ENABLED: True, "planner_enabled": True, "dry_run": False},
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["ownership"]["climate_automations"] == {"automation.hvac": "on"}
    assert store.data["ownership"]["hvac_control"] == {
        "zone_states": {"switch.zone": "off"},
        "main_state": {"hvac_mode": "heat", "target_temperature": 20},
        "required_evidence_lost": "hvac_acquisition_rollback_failed",
    }
    outcome = asyncio.run(executor.async_restore_safe_state("retry"))
    assert outcome.result == OutcomeResult.RESTORED
    assert restored_states == [
        (
            {"automation.hvac": "on"},
            {"switch.zone": "off"},
            {"hvac_mode": "heat", "target_temperature": 20},
        )
    ]
    assert store.data["ownership"] == {}


def test_executor_recovers_unresolved_main_before_new_acquisition(
    monkeypatch: object,
) -> None:
    restored_main_states: list[dict[str, Any]] = []

    class RecoveryOnlyDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_execute(self, action: PlanAction) -> object:
            raise AssertionError("new acquisition must wait for main recovery")

        async def async_restore(
            self,
            states: dict[str, str],
            zones: dict[str, Any],
            main_state: dict[str, Any],
        ) -> object:
            restored_main_states.append(dict(main_state))
            return SimpleNamespace(
                applied=False,
                rollback_succeeded=False,
                reason="hvac_release_failed",
                pre_state={"climate.daikin": "heat"},
                post_state={"climate.daikin": "heat"},
                saved_automation_states=states,
                saved_zone_states=zones,
                saved_main_state=main_state,
                command_sent=False,
            )

    monkeypatch.setattr(
        executor_module,
        "DaikinHVACAdapter",
        RecoveryOnlyDaikinAdapter,
    )
    now = datetime.now(UTC)
    action = PlanAction(
        "hvac-new-acquisition",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.DAIKIN,
        ActionKind.SET_HVAC,
        {"hvac_mode": "cool"},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    saved_main_state = {"hvac_mode": "off", "target_temperature": 20}
    store = FakeStore()
    store.data["ownership"] = {
        "hvac_control": {
            "zone_states": {},
            "main_state": saved_main_state,
            "required_evidence_lost": "hvac_acquisition_rollback_failed",
        },
    }
    executor = Executor(
        store,
        hass=FakeHass({"climate.daikin": "heat"}),
        entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"},
        options={
            **DEFAULT_OPTIONS,
            CONF_CLIMATE_CONTROL_ENABLED: True,
            "planner_enabled": True,
            "dry_run": False,
        },
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert restored_main_states == [saved_main_state]
    assert store.data["ownership"]["hvac_control"] == {
        "zone_states": {},
        "main_state": saved_main_state,
        "required_evidence_lost": "hvac_release_failed",
    }
    assert store.data["outcomes"][0].result == OutcomeResult.FAILED
    assert store.data["outcomes"][0].reason == "hvac_release_failed"


def test_executor_safe_restore_retains_only_unresolved_hvac_actuators(
    monkeypatch: object,
) -> None:
    class PartialDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(
            self,
            states: dict[str, str],
            zones: dict[str, str],
            main_state: dict[str, Any],
        ) -> object:
            assert states == {
                "automation.restored": "on",
                "automation.failed": "on",
            }
            assert zones == {
                "switch.restored": "off",
                "switch.failed": "off",
            }
            assert main_state == {"hvac_mode": "heat", "target_temperature": 20}
            return SimpleNamespace(
                applied=False,
                rollback_succeeded=False,
                reason="hvac_release_failed",
                pre_state={},
                post_state={},
                saved_automation_states={"automation.failed": "on"},
                saved_zone_states={"switch.failed": "off"},
                saved_main_state={"hvac_mode": "heat", "target_temperature": 20},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", PartialDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {
            "automation.restored": "on",
            "automation.failed": "on",
        },
        "hvac_control": {
            "phase": "peak_coast",
            "zone_states": {
                "switch.restored": "off",
                "switch.failed": "off",
            },
            "main_state": {"hvac_mode": "heat", "target_temperature": 20},
        },
        "planner_takeover_started_at": "2026-01-01T00:00:00+00:00",
        "planner_hvac_action_expires_at": "2026-01-01T00:02:00+00:00",
    }
    executor = Executor(store, hass=FakeHass())

    outcome = asyncio.run(executor.async_restore_safe_state("retry"))

    assert outcome.result == OutcomeResult.FAILED
    assert store.data["ownership"] == {
        "climate_automations": {"automation.failed": "on"},
        "hvac_control": {
            "phase": "peak_coast",
            "zone_states": {"switch.failed": "off"},
            "main_state": {"hvac_mode": "heat", "target_temperature": 20},
            "required_evidence_lost": "hvac_release_failed",
        },
        "planner_takeover_started_at": "2026-01-01T00:00:00+00:00",
        "planner_hvac_action_expires_at": "2026-01-01T00:02:00+00:00",
    }


def test_executor_applies_enphase_profile_and_saves_original(monkeypatch: object) -> None:
    class FakeEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_execute(self, action: PlanAction, *, owned_baseline: str | None = None) -> object:
            return type(
                "Result",
                (),
                {
                    "applied": True,
                    "reason": "profile_set",
                    "pre_state": {"select.enphase": "AI Optimisation"},
                    "post_state": {"select.enphase": "Self-Consumption"},
                    "saved_profile": "AI Optimisation",
                    "changed_profile_at": True,
                    "command_sent": True,
                    "rollback_succeeded": None,
                },
            )()

    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", FakeEnphaseAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "enphase",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.ENPHASE,
        ActionKind.SET_PROFILE,
        {},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"select.enphase": "AI Optimisation"}),
        entry_data={CONF_ENPHASE_PROFILE: "select.enphase"},
        options={CONF_ENPHASE_CONTROL_ENABLED: True},
    )
    executor.entry_data[CONF_ENPHASE_AI_PROFILE] = "AI Optimisation"
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan))

    assert store.data["outcomes"][0].result == "applied"
    assert store.data["ownership"]["enphase_profile"] == "AI Optimisation"
    assert "enphase_profile_changed_at" in store.data["ownership"]


def test_executor_retains_uncertain_enphase_command_until_safe_restore(monkeypatch: object) -> None:
    restored_profiles: list[str] = []

    class UncertainEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_execute(self, action: PlanAction, *, owned_baseline: str | None = None) -> object:
            return SimpleNamespace(
                applied=False,
                reason="enphase_profile_not_confirmed_rollback_failed",
                pre_state={CONF_ENPHASE_PROFILE: "AI Optimisation"},
                post_state={CONF_ENPHASE_PROFILE: "unknown"},
                saved_profile="AI Optimisation",
                changed_profile_at=False,
                command_sent=True,
                rollback_succeeded=False,
            )

        async def async_restore_profile(self, profile: str) -> object:
            restored_profiles.append(profile)
            return SimpleNamespace(
                applied=True,
                reason="enphase_profile_applied",
                pre_state={CONF_ENPHASE_PROFILE: "unknown"},
                post_state={CONF_ENPHASE_PROFILE: "AI Optimisation"},
            )

    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", UncertainEnphaseAdapter)
    now = datetime.now(UTC)
    action = PlanAction(
        "enphase-uncertain",
        "plan-1",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.ENPHASE,
        ActionKind.SET_PROFILE,
        {"profile": "Self-Consumption"},
        [],
        [],
        1.0,
        1.0,
    )
    plan = EnergyPlan(
        "plan-1",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "test",
        1.0,
        None,
        [action],
        [],
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=FakeHass({"select.enphase": "AI Optimisation"}),
        entry_data={
            CONF_ENPHASE_PROFILE: "select.enphase",
            CONF_ENPHASE_AI_PROFILE: "AI Optimisation",
        },
        options={**DEFAULT_OPTIONS, CONF_ENPHASE_CONTROL_ENABLED: True, "planner_enabled": True, "dry_run": False},
    )
    _arm_store(store, executor)

    asyncio.run(executor.async_evaluate(plan, _context(now)))

    assert store.data["ownership"]["enphase_profile"] == "AI Optimisation"
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED
    outcome = asyncio.run(executor.async_restore_safe_state("retry"))
    assert outcome.result == OutcomeResult.RESTORED
    assert restored_profiles == ["AI Optimisation"]
    assert store.data["ownership"] == {}


def test_executor_restore_safe_state_reports_failed_restore(monkeypatch: object) -> None:
    ev_adapter_kwargs: list[dict[str, Any]] = []

    class FakeEVAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any], **kwargs: Any) -> None:
            ev_adapter_kwargs.append(kwargs)

        async def async_restore(self, state: dict[str, Any]) -> object:
            return type(
                "Result",
                (),
                {"applied": False, "reason": "ev_restore_failed", "pre_state": {"ev": "on"}, "post_state": {}},
            )()

    class FakeDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            return type(
                "Result",
                (),
                {"applied": True, "reason": "hvac_restored", "pre_state": {}, "post_state": {"hvac": "on"}},
            )()

    class FakeEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore_ai(self) -> object:
            return type(
                "Result",
                (),
                {"applied": False, "reason": "enphase_profile_unavailable", "pre_state": {}, "post_state": {}},
            )()

    monkeypatch.setattr(executor_module, "EVChargerAdapter", FakeEVAdapter)
    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FakeDaikinAdapter)
    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", FakeEnphaseAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "climate_automations": {"automation.hvac": "off"},
        "planner_takeover_started_at": "2026-01-01T00:00:00+00:00",
        "enphase_profile": "AI Optimisation",
        "enphase_profile_changed_at": "2026-01-01T00:00:00+00:00",
    }
    executor = Executor(
        store,
        hass=FakeHass(),
        options={
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 17,
            CONF_EV_CONFIRMATION_RETRIES: 4,
        },
    )

    outcome = asyncio.run(executor.async_restore_safe_state("manual"))

    assert outcome.result == "failed"
    assert outcome.reason == "manual:ev_restore_failed:hvac_restored:enphase_profile_unavailable"
    assert store.data["ownership"] == {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "enphase_profile": "AI Optimisation",
        "enphase_profile_changed_at": "2026-01-01T00:00:00+00:00",
    }
    assert outcome.post_state["ownership"] == "partially_cleared"
    assert outcome.post_state["remaining_ownership"] == [
        "enphase_profile",
        "enphase_profile_changed_at",
        "ev_smart_charging_state",
    ]
    assert callable(ev_adapter_kwargs[0].pop("command_guard"))
    assert ev_adapter_kwargs == [
        {
            "confirmation_timeout_seconds": 17.0,
            "confirmation_retries": 4,
        }
    ]


def test_executor_restore_device_control_restores_only_selected_asset(monkeypatch: object) -> None:
    restored: list[dict[str, Any]] = []

    class FakeEVAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any], **kwargs: Any) -> None:
            pass

        async def async_restore(self, state: dict[str, Any] | None = None) -> object:
            restored.append(dict(state or {}))
            return SimpleNamespace(
                applied=True,
                reason="ev_restored",
                pre_state={"switch.ev": "on"},
                post_state={"switch.ev": "off"},
            )

    class UnexpectedAdapter(_HVACAdapterDouble):
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("An unrelated device adapter was constructed")

    monkeypatch.setattr(executor_module, "EVChargerAdapter", FakeEVAdapter)
    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", UnexpectedAdapter)
    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", UnexpectedAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "climate_automations": {"automation.hvac": "off"},
        "hvac_control": {"phase": "preconditioning"},
        "enphase_profile": "AI Optimisation",
        "enphase_profile_changed_at": "2026-01-01T00:00:00+00:00",
    }
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                }
            }
        }
    }
    executor = Executor(store, hass=hass, entry_id="ev-a")

    outcome = asyncio.run(executor.async_restore_device_control("ev", "ev_control_disabled"))

    assert outcome.result == OutcomeResult.RESTORED
    assert restored == [{}]
    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "off"},
        "hvac_control": {"phase": "preconditioning"},
        "enphase_profile": "AI Optimisation",
        "enphase_profile_changed_at": "2026-01-01T00:00:00+00:00",
    }
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert hass.services.calls[-1] == (
        "persistent_notification",
        "dismiss",
        {"notification_id": "ha_energy_planner_restore_safe_state_ev_ev-a"},
    )


def test_executor_restore_device_control_rejects_unknown_asset() -> None:
    executor = Executor(FakeStore(), hass=FakeHass())

    with pytest.raises(ValueError, match="Unsupported device control asset"):
        asyncio.run(executor.async_restore_device_control("unknown", "test"))


def test_executor_restore_safe_state_retains_ownership_without_hass() -> None:
    store = FakeStore()
    ownership = {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "climate_automations": {"automation.hvac": "on"},
    }
    store.data["ownership"] = ownership

    outcome = asyncio.run(Executor(store).async_restore_safe_state("shutdown"))

    assert outcome.result == "failed"
    assert outcome.reason == "shutdown:home_assistant_unavailable"
    assert outcome.post_state == {
        "ownership": "retained",
        "remaining_ownership": ["climate_automations", "ev_smart_charging_state"],
    }
    assert store.data["ownership"] == ownership


def test_executor_restore_confirms_reservation_only_ev_stop() -> None:
    now = datetime.now(UTC)
    hass = FakeHass({"switch.ev_charger": "on"})
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev_charger"},
        options={CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0},
        entry_id="ev-a",
    )

    outcome = asyncio.run(executor.async_restore_safe_state("entry_unload"))

    assert outcome.result == OutcomeResult.RESTORED
    assert hass.services.calls[0] == (
        "switch",
        "turn_off",
        {"entity_id": "switch.ev_charger"},
    )
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["ev_grid_reservation"] == {"active": False}


def test_executor_restore_retains_unconfirmed_reservation_only_ev_load() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.old_charging": "disconnected",
            "button.old_stop": "unknown",
            "switch.new_charger": "on",
        }
    )
    reservation = {
        "load_kw": 7.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
    }
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {"ev-a": reservation},
        }
    }
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_command_entity_id": "button.old_start",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGING: "binary_sensor.old_charging",
            CONF_EV_CHARGER: "button.old_stop",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.new_charger",
        },
        options={CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0},
        entry_id="ev-a",
    )

    outcome = asyncio.run(executor.async_restore_safe_state("entry_unload"))

    assert outcome.result == OutcomeResult.FAILED
    assert outcome.reason == ("entry_unload:ev_control_unavailable")
    assert all(call[0] != "button" for call in hass.services.calls)
    assert all(call[2].get("entity_id") != "switch.new_charger" for call in hass.services.calls)
    retained = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert retained["retain_when_unloaded"] is True
    assert store.data["ev_grid_reservation"]["active"] is True
    assert store.data["ownership"] == {
        "ev_smart_charging_command_entity_id": "button.old_start",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGING: "binary_sensor.old_charging",
            CONF_EV_CHARGER: "button.old_stop",
        },
    }


def test_executor_restore_uses_owned_ev_control_topology_after_reconfigure() -> None:
    hass = FakeHass(
        {
            "binary_sensor.old_charging": "off",
            "button.old_start": "unknown",
            "input_boolean.old_stop": "on",
            "button.new_start": "unknown",
            "input_boolean.new_stop": "on",
        }
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "unknown",
        },
        "ev_smart_charging_command_entity_id": "button.old_start",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGING: "binary_sensor.old_charging",
            CONF_EV_CHARGER: "input_boolean.old_stop",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "input_boolean.new_stop",
        },
    )

    outcome = asyncio.run(executor.async_restore_safe_state("entry_unload"))

    assert outcome.result == OutcomeResult.RESTORED
    assert store.data["ownership"] == {}
    assert hass.services.calls[0] == (
        "input_boolean",
        "turn_off",
        {"entity_id": "input_boolean.old_stop"},
    )
    assert all(call[2].get("entity_id") != "input_boolean.new_stop" for call in hass.services.calls)
    assert hass.states.values["input_boolean.new_stop"] == "on"


def test_executor_restore_safe_state_continues_after_asset_exception(monkeypatch: object) -> None:
    class RaisingEVAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any], **kwargs: Any) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            raise RuntimeError("service failure")

    class SuccessfulDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            return SimpleNamespace(
                applied=True,
                reason="hvac_restored",
                pre_state={"automation.hvac": "off"},
                post_state={"automation.hvac": "on"},
            )

    monkeypatch.setattr(executor_module, "EVChargerAdapter", RaisingEVAdapter)
    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", SuccessfulDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "climate_automations": {"automation.hvac": "on"},
    }

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_restore_safe_state("manual"))

    assert outcome.result == "failed"
    assert outcome.reason == "manual:ev_restore_exception:hvac_restored"
    assert outcome.post_state["automation.hvac"] == "on"
    assert outcome.post_state["ownership"] == "partially_cleared"
    assert store.data["ownership"] == {"ev_smart_charging_state": {"switch.ev": "on"}}


def test_executor_restore_clears_ev_and_retains_failed_hvac_and_enphase(monkeypatch: object) -> None:
    class SuccessfulEVAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any], **kwargs: Any) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            return SimpleNamespace(applied=True, reason="ev_restored", pre_state={}, post_state={})

    class FailedDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            return SimpleNamespace(applied=False, reason="hvac_unavailable", pre_state={}, post_state={})

    class RaisingEnphaseAdapter:
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore_ai(self) -> object:
            raise RuntimeError("service failure")

    monkeypatch.setattr(executor_module, "EVChargerAdapter", SuccessfulEVAdapter)
    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FailedDaikinAdapter)
    monkeypatch.setattr(executor_module, "EnphaseProfileAdapter", RaisingEnphaseAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {"switch.ev": "on"},
        "climate_automations": {"automation.hvac": "on"},
        "enphase_profile": "AI Optimisation",
    }

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_restore_safe_state("manual"))

    assert outcome.result == "failed"
    assert outcome.reason == "manual:ev_restored:hvac_unavailable:enphase_restore_exception"
    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "enphase_profile": "AI Optimisation",
        "hvac_control": {
            "zone_states": {},
            "required_evidence_lost": "hvac_release_failed",
        },
    }


def test_executor_restore_retains_hvac_after_adapter_exception(monkeypatch: object) -> None:
    class RaisingDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, state: dict[str, Any]) -> object:
            raise RuntimeError("service failure")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", RaisingDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {"climate_automations": {"automation.hvac": "on"}}

    outcome = asyncio.run(Executor(store, hass=FakeHass()).async_restore_safe_state("manual"))

    assert outcome.result == "failed"
    assert "hvac_restore_exception" in outcome.reason
    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {},
            "required_evidence_lost": "hvac_release_failed",
        },
    }


@pytest.mark.parametrize("main_superseded", [True, False])
def test_safe_state_exception_does_not_reintroduce_inflight_manual_hvac_changes(
    monkeypatch: object,
    main_superseded: bool,
) -> None:
    class RaisingDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, *args: object) -> object:
            if main_superseded:
                assert executor.mark_pending_hvac_manual_override() is True
            assert executor.mark_pending_hvac_zone_manual_override("climate.bedrooms") is True
            raise RuntimeError("unexpected adapter failure")

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", RaisingDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {
                "climate.bedrooms": {"target_temperature": 21},
                "switch.living": "off",
            },
            "main_state": {"hvac_mode": "off", "target_temperature": 20},
            "phase": "peak_coast",
        },
    }
    executor = Executor(store, hass=FakeHass())

    outcome = asyncio.run(executor.async_restore_safe_state("manual"))

    assert outcome.result == OutcomeResult.FAILED
    assert "hvac_restore_exception" in outcome.reason
    assert store.flush_count == 1
    assert store.data["ownership"] == {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {"switch.living": "off"},
            "phase": "peak_coast",
            "required_evidence_lost": "hvac_release_failed",
            **({} if main_superseded else {"main_state": {"hvac_mode": "off", "target_temperature": 20}}),
        },
    }


def test_safe_state_failed_result_filters_inflight_manual_zone(
    monkeypatch: object,
) -> None:
    class FailedDaikinAdapter(_HVACAdapterDouble):
        def __init__(self, hass: object, entry_data: dict[str, Any]) -> None:
            pass

        async def async_restore(self, *args: object) -> object:
            assert executor.mark_pending_hvac_zone_manual_override("climate.bedrooms") is True
            return SimpleNamespace(
                applied=False,
                rollback_succeeded=False,
                reason="hvac_release_failed",
                pre_state={},
                post_state={},
                saved_automation_states={"automation.hvac": "on"},
                saved_zone_states={
                    "climate.bedrooms": {"target_temperature": 21},
                    "switch.living": "off",
                },
                saved_main_state={},
                command_sent=False,
            )

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", FailedDaikinAdapter)
    store = FakeStore()
    store.data["ownership"] = {
        "climate_automations": {"automation.hvac": "on"},
        "hvac_control": {
            "zone_states": {
                "climate.bedrooms": {"target_temperature": 21},
                "switch.living": "off",
            },
            "phase": "peak_coast",
        },
    }
    executor = Executor(store, hass=FakeHass())

    outcome = asyncio.run(executor.async_restore_safe_state("manual"))

    assert outcome.result == OutcomeResult.FAILED
    assert store.data["ownership"]["hvac_control"]["zone_states"] == {
        "switch.living": "off",
    }


def test_executor_notification_helpers_skip_when_unavailable() -> None:
    class UnavailableServices(FakeServices):
        def has_service(self, domain: str, service: str) -> bool:
            return False

    hass = FakeHass()
    hass.services = UnavailableServices(hass.states)
    executor = Executor(FakeStore(), hass=hass)

    asyncio.run(executor._async_create_notification(title="Title", message="Message", notification_id="id"))
    asyncio.run(executor._async_dismiss_notification("id"))
    asyncio.run(
        Executor(FakeStore())._async_create_notification(title="Title", message="Message", notification_id="id")
    )
    asyncio.run(Executor(FakeStore())._async_dismiss_notification("id"))

    assert hass.services.calls == []


def test_executor_message_and_service_target_helpers_cover_edge_cases() -> None:
    now = datetime.now(UTC)
    ev_stop = PlanAction("ev-stop", "plan-1", now, now, ActionAsset.EV, ActionKind.EV_STOP, {}, [], [], None, 1.0)
    hvac = PlanAction("hvac", "plan-1", now, now, ActionAsset.DAIKIN, ActionKind.SET_HVAC, {}, [], [], None, 1.0)
    enphase = PlanAction(
        "enphase", "plan-1", now, now, ActionAsset.ENPHASE, ActionKind.SET_PROFILE, {}, [], [], None, 1.0
    )

    assert _service_target_for_action(ev_stop, {CONF_EV_CHARGER: "switch.ev_stop"}) == "switch.ev_stop"
    assert _service_target_for_action(hvac, {"daikin_climate_entity": "climate.daikin"}) == "climate.daikin"
    assert (
        _service_target_for_action(enphase, {CONF_ENPHASE_PROFILE: "select.enphase"})
        == "select.select_option:select.enphase"
    )
    assert _profile_control_service_for_target({}, "sensor.enphase") is None
    assert _profile_control_service_for_target({}, None) is None
    assert f"{('x' * 497)}..." in _restore_notification_message("x" * 600)
    assert _clean_reason_codes(["", "  multi\n space  ", "x" * 100]) == ["multi space", ("x" * 77) + "..."]
    assert "not specified" in _plan_fallback_message(
        EnergyPlan(
            "plan-1", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1.0, None, [], []
        ),
        "Summary.",
        [],
    )


@pytest.mark.parametrize("interruption", ["none", "failure", "cancel"])
@pytest.mark.parametrize("barrier_phase", ["persistence", "dispatch"])
def test_concurrent_ev_starts_hold_capacity_across_persistence_and_dispatch(interruption, barrier_phase) -> None:
    async def run() -> None:
        persisted = asyncio.Event()
        release_save = asyncio.Event()

        class BarrierStore(FakeStore):
            async def async_flush(self) -> None:
                if self.flush_count == 0 and barrier_phase == "persistence":
                    persisted.set()
                    await release_save.wait()
                await super().async_flush()

        now = datetime.now(UTC)
        hass = FakeHass({"switch.a": "off", "switch.b": "off", "binary_sensor.connected": "on"})
        hass.data = {}
        hass.config_entries = SimpleNamespace(
            async_entries=lambda domain: [SimpleNamespace(entry_id=name, runtime_data=object()) for name in ("a", "b")]
        )
        options = {
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
            CONF_EV_CONFIRMATION_RETRIES: 0,
        }
        first = Executor(
            BarrierStore(),
            hass=hass,
            entry_id="a",
            options=options,
            entry_data={CONF_EV_CHARGER: "switch.a", CONF_EV_CONNECTED: "binary_sensor.connected"},
        )
        second = Executor(
            FakeStore(),
            hass=hass,
            entry_id="b",
            options=options,
            entry_data={CONF_EV_CHARGER: "switch.b", CONF_EV_CONNECTED: "binary_sensor.connected"},
        )
        context = _context(now)
        context.ev_connected = True
        context.slots[0].projected_ev_load_kw = 7.0
        original = hass.services.async_call

        async def accept_or_interrupt(domain, service, data, **kwargs):
            await original(domain, service, data, **kwargs)
            if data.get("entity_id") == "switch.a" and service == "turn_on":
                if barrier_phase == "dispatch":
                    persisted.set()
                    await release_save.wait()
                if interruption == "failure":
                    raise RuntimeError("accepted but response failed")
                if interruption == "cancel":
                    raise asyncio.CancelledError

        hass.services.async_call = accept_or_interrupt
        task = asyncio.create_task(first.async_manual_ev_charging(True, context))
        try:
            await asyncio.wait_for(persisted.wait(), timeout=2)
            assert hass.states.values["switch.a"] == ("off" if barrier_phase == "persistence" else "on")
            rejected = await asyncio.wait_for(second.async_manual_ev_charging(True, context), timeout=2)
            assert rejected.reason == "multi_ev_grid_import_limit_exceeded"
            assert hass.states.values["switch.b"] == "off"
            reservations = hass.data["ha_energy_planner"]["ev_grid_reservations"]
            assert set(reservations) == {"a"}
            assert sum(item["load_kw"] for item in reservations.values()) + 1 <= 10
            release_save.set()
            if interruption == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert set(reservations) == {"a"}
                assert first.store.data["ownership"]
            else:
                result = await task
                assert result.applied is (interruption == "none")
                if interruption == "failure":
                    assert result.rollback_succeeded is True
                    assert reservations == {}
            hass.services.async_call = original
            # Confirmed stop releases both successful and uncertain accepted starts.
            stopped = await first.async_manual_ev_charging(False, context)
            assert stopped.applied
            assert reservations == {}
            admitted = await second.async_manual_ev_charging(True, context)
            assert admitted.applied
            assert set(reservations) == {"b"}
            assert hass.states.values["switch.a"] == "off"
            assert hass.states.values["switch.b"] == "on"
        finally:
            release_save.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("stop_confirmed", [True, False])
def test_concurrent_ev_start_cannot_use_capacity_until_stop_is_confirmed(stop_confirmed) -> None:
    async def run() -> None:
        stopping = asyncio.Event()
        release_stop = asyncio.Event()
        hass = FakeHass({"switch.a": "off", "switch.b": "off", "binary_sensor.connected": "on"})
        hass.data = {}
        hass.config_entries = SimpleNamespace(
            async_entries=lambda domain: [SimpleNamespace(entry_id=name, runtime_data=object()) for name in ("a", "b")]
        )
        options = {
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
            CONF_EV_CONFIRMATION_RETRIES: 0,
        }
        first, second = [
            Executor(
                FakeStore(),
                hass=hass,
                entry_id=name,
                options=options,
                entry_data={CONF_EV_CHARGER: f"switch.{name}", CONF_EV_CONNECTED: "binary_sensor.connected"},
            )
            for name in ("a", "b")
        ]
        context = _context(datetime.now(UTC))
        context.ev_connected = True
        context.slots[0].projected_ev_load_kw = 7.0
        assert (await first.async_manual_ev_charging(True, context)).applied
        original = hass.services.async_call

        async def delayed_stop(domain, service, data, **kwargs):
            if data.get("entity_id") == "switch.a" and service == "turn_off":
                stopping.set()
                await release_stop.wait()
                if not stop_confirmed:
                    return
            await original(domain, service, data, **kwargs)

        hass.services.async_call = delayed_stop
        task = asyncio.create_task(first.async_manual_ev_charging(False, context))
        try:
            await asyncio.wait_for(stopping.wait(), timeout=2)
            waiting = await second.async_manual_ev_charging(True, context)
            assert waiting.reason == "multi_ev_grid_import_limit_exceeded"
            release_stop.set()
            stopped = await task
            assert stopped.applied is stop_confirmed
            result = await second.async_manual_ev_charging(True, context)
            assert result.applied is stop_confirmed
            reservations = hass.data["ha_energy_planner"]["ev_grid_reservations"]
            assert set(reservations) == ({"b"} if stop_confirmed else {"a"})
            assert not (hass.states.values["switch.a"] == hass.states.values["switch.b"] == "on")
        finally:
            release_stop.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_multiple_ev_entries_share_atomic_grid_capacity_reservations() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_a_connected": "on",
            "binary_sensor.ev_b_connected": "on",
            "input_boolean.ev_a_charger": "off",
            "input_boolean.ev_b_charger": "off",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id="ev-a", runtime_data=object()),
            SimpleNamespace(entry_id="ev-b", runtime_data=object()),
        ]
    )
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_EV_CHARGE_RATE_KW: 7.0,
        CONF_GRID_IMPORT_LIMIT_KW: 10.0,
    }
    store_a = FakeStore()
    store_b = FakeStore()
    executor_a = Executor(
        store_a,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_a_connected",
            CONF_EV_CHARGER: "input_boolean.ev_a_charger",
        },
        options=options,
        entry_id="ev-a",
    )
    executor_b = Executor(
        store_b,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_b_connected",
            CONF_EV_CHARGER: "input_boolean.ev_b_charger",
        },
        options=options,
        entry_id="ev-b",
    )
    _arm_store(store_a, executor_a)
    _arm_store(store_b, executor_b)

    def plan_for(entry_id: str, kind: ActionKind, charging: bool) -> EnergyPlan:
        action = PlanAction(
            action_id=f"{entry_id}-{kind}",
            plan_id=f"plan-{entry_id}-{kind}",
            execute_not_before=now - timedelta(minutes=1),
            execute_not_after=now + timedelta(minutes=1),
            asset=ActionAsset.EV,
            kind=kind,
            desired_state={
                "charging_required_now": charging,
                "projected_load_kw_now": 7.0 if charging else 0.0,
            },
            hard_constraints=[],
            reason_codes=[],
            expected_cost_delta=None,
            confidence=1.0,
        )
        return EnergyPlan(
            plan_id=action.plan_id,
            created_at=now,
            horizon_hours=24,
            interval_minutes=5,
            status="current",
            health=InputHealth.HEALTHY,
            mode=PlannerMode.ACTIVE_HEALTHY,
            summary="test",
            confidence=1.0,
            estimated_daily_cost=None,
            actions=[action],
            preview=[],
        )

    context_a = _context(now)
    context_a.ev_connected = True
    context_a.slots[0].projected_ev_load_kw = 7.0
    context_b = _context(now)
    context_b.ev_connected = True
    context_b.slots[0].projected_ev_load_kw = 7.0

    asyncio.run(executor_a.async_evaluate(plan_for("ev-a", ActionKind.EV_START, True), context_a))
    asyncio.run(executor_b.async_evaluate(plan_for("ev-b", ActionKind.EV_START, True), context_b))

    assert store_a.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store_b.data["outcomes"][-1].result == OutcomeResult.REJECTED
    assert store_b.data["outcomes"][-1].reason == "multi_ev_grid_import_limit_exceeded"
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}

    asyncio.run(executor_a.async_evaluate(plan_for("ev-a", ActionKind.EV_STOP, False), context_a))
    asyncio.run(executor_b.async_evaluate(plan_for("ev-b", ActionKind.EV_START, True), context_b))

    assert store_a.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store_b.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-b"}

    disconnected = _context(now)
    disconnected.ev_connected = False
    empty_plan = plan_for("ev-b", ActionKind.EV_STOP, False)
    empty_plan.actions = []
    asyncio.run(executor_b.async_evaluate(empty_plan, disconnected))

    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store_b.data["ownership"] == {}
    assert store_b.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store_b.data["outcomes"][-1].desired_state["charging_reason"] == "ev_disconnected_safety_stop"


def test_manual_ev_commands_share_capacity_and_release_it_on_stop() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_a_connected": "on",
            "binary_sensor.ev_b_connected": "on",
            "input_boolean.ev_a_charger": "off",
            "input_boolean.ev_b_charger": "off",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id="ev-a", runtime_data=object()),
            SimpleNamespace(entry_id="ev-b", runtime_data=object()),
        ]
    )
    options = {
        CONF_EV_CHARGE_RATE_KW: 7.0,
        CONF_GRID_IMPORT_LIMIT_KW: 10.0,
    }
    store_a = FakeStore()
    store_b = FakeStore()
    executor_a = Executor(
        store_a,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_a_connected",
            CONF_EV_CHARGER: "input_boolean.ev_a_charger",
        },
        options=options,
        entry_id="ev-a",
    )
    executor_b = Executor(
        store_b,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_b_connected",
            CONF_EV_CHARGER: "input_boolean.ev_b_charger",
        },
        options=options,
        entry_id="ev-b",
    )
    context_a = _context(now)
    context_b = _context(now)

    started_a = asyncio.run(executor_a.async_manual_ev_charging(True, context_a))
    blocked_b = asyncio.run(executor_b.async_manual_ev_charging(True, context_b))
    assert store_a.data["ownership"]["ev_smart_charging_command_entity_id"] == ("input_boolean.ev_a_charger")

    stopped_a = asyncio.run(executor_a.async_manual_ev_charging(False, None))
    started_b = asyncio.run(executor_b.async_manual_ev_charging(True, context_b))

    assert started_a.applied is True
    assert blocked_b.applied is False
    assert blocked_b.reason == "multi_ev_grid_import_limit_exceeded"
    assert stopped_a.applied is True
    assert store_a.data["ownership"] == {}
    assert started_b.applied is True
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-b"}


def test_manual_ev_start_is_safety_stopped_while_planner_is_disabled_and_dry_run() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_charger": "off",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id="ev-a", runtime_data=object()),
            SimpleNamespace(entry_id="ev-b", runtime_data=object()),
        ]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
        },
        options={
            **DEFAULT_OPTIONS,
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    started = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))
    assert started.applied is True
    assert hass.states.values["input_boolean.ev_charger"] == "on"

    inactive_context = _context(now)
    inactive_context.ev_connected = True
    inactive_context.active_overrides = [
        Override(
            kind="manual_ev_charging",
            source="button",
            expires_at=now + timedelta(hours=1),
            reason="manual_start",
        )
    ]
    inactive_plan = EnergyPlan(
        plan_id="inactive-disconnect",
        created_at=now - timedelta(minutes=10),
        horizon_hours=24,
        interval_minutes=5,
        status="disabled",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DISABLED,
        summary="Planner disabled and dry-run enabled",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )

    asyncio.run(executor.async_evaluate(inactive_plan, inactive_context))

    assert hass.states.values["input_boolean.ev_charger"] == "on"
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}

    hass.states.values["binary_sensor.ev_connected"] = "off"
    inactive_context.ev_connected = False
    asyncio.run(executor.async_evaluate(inactive_plan, inactive_context))

    assert hass.states.values["input_boolean.ev_charger"] == "off"
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].desired_state["charging_reason"] == "ev_disconnected_safety_stop"


def test_manual_ev_stop_uses_owned_topology_after_reconfigure() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "switch.old_charger": "on",
            "switch.new_charger": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
        "ev_smart_charging_command_entity_id": "switch.old_charger",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGER: "switch.old_charger",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.new_charger"},
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(False, None))

    assert result.applied is True
    assert _without_ev_restore_dismissals(hass) == [("switch", "turn_off", {"entity_id": "switch.old_charger"})]
    assert hass.states.values["switch.old_charger"] == "off"
    assert hass.states.values["switch.new_charger"] == "on"
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].service_target == "switch.old_charger"
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["outcomes"][-1].service_target == "switch.old_charger"


def test_ev_auto_start_compensation_uses_audited_stop_path() -> None:
    hass = FakeHass({"input_boolean.ev_charger": "on"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "input_boolean.ev_charger",
            CONF_EV_CHARGING: "input_boolean.ev_charger",
        },
    )

    result = asyncio.run(executor.async_compensate_ev_auto_start(None))

    assert result.applied is True
    assert hass.states.values["input_boolean.ev_charger"] == "off"
    assert _without_ev_restore_dismissals(hass)[0] == (
        "input_boolean",
        "turn_off",
        {"entity_id": "input_boolean.ev_charger"},
    )
    assert _without_ev_restore_dismissals(hass)[1][0:2] == ("persistent_notification", "create")
    assert "Charge now" in _without_ev_restore_dismissals(hass)[1][2]["message"]
    outcome = store.data["outcomes"][-1]
    assert outcome.action_id == "ev_auto_start_compensation"
    assert outcome.kind == "ev_stop"
    assert outcome.desired_state["charging_reason"] == "ev_auto_start_compensation"


def test_auto_start_compensation_noop_does_not_report_charging_interrupted() -> None:
    hass = FakeHass({"input_boolean.ev_charger": "off"})
    store = FakeStore()
    executor = Executor(store, hass=hass, entry_data={CONF_EV_CHARGER: "input_boolean.ev_charger"})
    result = asyncio.run(executor.async_compensate_ev_auto_start(None))
    assert result.applied
    assert not result.command_sent
    assert _without_ev_restore_dismissals(hass) == []
    assert store.data["outcomes"][-1].result == OutcomeResult.SKIPPED


@pytest.mark.parametrize("confirmed", [True, False])
def test_auto_start_compensation_dispatches_when_switch_feedback_is_stale(
    monkeypatch: pytest.MonkeyPatch,
    confirmed: bool,
) -> None:
    charger = "switch.ev_charger"
    connector = "sensor.ev_connector"
    plugged = "binary_sensor.ev_connected"
    hass = FakeHass({charger: "off", connector: "CHARGING", plugged: "on"})
    original_call = hass.services.async_call

    async def stop(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if confirmed and service == "turn_off":
            hass.states.values[connector] = "SUSPENDED_EVSE"

    monkeypatch.setattr(hass.services, "async_call", stop)
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: charger, CONF_EV_CHARGING: connector, CONF_EV_CONNECTED: plugged},
        options={CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0, CONF_EV_CONFIRMATION_RETRIES: 0},
    )

    result = asyncio.run(executor.async_compensate_ev_auto_start(None))

    assert result.command_sent
    assert result.applied is confirmed
    assert result.safe_state_confirmed is confirmed
    assert _device_calls(hass) == [("switch", "turn_off", {"entity_id": charger})] * (1 if confirmed else 2)
    limits = store.data["command_rate_limits"]
    assert isinstance(limits["ev:ev_stop"], datetime)
    assert ("ev_safety_stop_failed_at" in limits) is not confirmed
    assert any(call[:2] == ("persistent_notification", "create") for call in hass.services.calls) is confirmed
    outcome = store.data["outcomes"][-1]
    assert outcome.result == (OutcomeResult.APPLIED if confirmed else OutcomeResult.FAILED)
    assert outcome.reason == ("ev_charging_stopped_confirmed" if confirmed else "ev_charging_confirmation_timeout")


def test_compensated_manual_ev_stop_is_successful() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "unavailable",
            "switch.ev_charger": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
        "ev_smart_charging_command_entity_id": "switch.ev_charger",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGER: "switch.ev_charger",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev_charger",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
            CONF_EV_CONFIRMATION_RETRIES: 0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(False, None))

    assert result.applied is True
    assert result.reason == "ev_safe_stop_compensated"
    assert _without_ev_restore_dismissals(hass) == [
        ("switch", "turn_off", {"entity_id": "switch.ev_charger"}),
        ("switch", "turn_off", {"entity_id": "switch.ev_charger"}),
    ]
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert "control_pause" not in store.data
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].reason == "ev_safe_stop_compensated"


def test_unconfirmed_owned_manual_ev_stop_fails_closed() -> None:
    now = datetime.now(UTC)
    reservation = {
        "load_kw": 7.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
    }
    hass = FakeHass(
        {
            "input_boolean.ev_start": "on",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {"ev-a": reservation},
        }
    }

    async def ignore_stop(domain, service, data, blocking=False):
        hass.services.calls.append((domain, service, data))

    hass.services.async_call = ignore_stop
    ownership = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
        "ev_smart_charging_command_entity_id": "input_boolean.ev_start",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
    }
    store = FakeStore()
    store.data["ownership"] = ownership
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(False, None))

    assert result.applied is False
    assert result.reason == "ev_stop_not_confirmed"
    assert store.data["ownership"] == ownership
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"] == {
        **reservation,
        "retain_when_unloaded": True,
    }
    assert store.data["control_pause"]["reason"] == "ev_stop_not_confirmed"
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED


def test_manual_ev_control_fails_closed_without_home_assistant() -> None:
    store = FakeStore()
    executor = Executor(store)

    result = asyncio.run(executor.async_manual_ev_charging(False, None))

    assert result.applied is False
    assert result.reason == "home_assistant_unavailable"
    assert store.data["outcomes"][-1].result == OutcomeResult.REJECTED


def test_manual_ev_start_rejects_missing_grid_projection_context() -> None:
    hass = FakeHass()
    hass.data = {}
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(True, None))
    unavailable_context = _context(datetime.now(UTC))
    unavailable_context.slots[0].baseline_load_forecast_kw = None
    unavailable_context.slots[0].pv_forecast_kw = None
    unavailable_result = asyncio.run(executor.async_manual_ev_charging(True, unavailable_context))
    stale_context = _context(datetime.now(UTC) - timedelta(hours=3))
    stale_result = asyncio.run(executor.async_manual_ev_charging(True, stale_context))
    expired_plan_context = _context(datetime.now(UTC) - timedelta(minutes=6))
    expired_plan_result = asyncio.run(executor.async_manual_ev_charging(True, expired_plan_context))
    future_context = _context(datetime.now(UTC) + timedelta(minutes=1))
    future_result = asyncio.run(executor.async_manual_ev_charging(True, future_context))
    unsafe_context = _context(datetime.now(UTC))
    unsafe_context.input_health = InputHealth.UNSAFE
    unsafe_result = asyncio.run(executor.async_manual_ev_charging(True, unsafe_context))
    naive_context = _context(datetime.now(UTC))
    naive_context.created_at = datetime.now()
    naive_result = asyncio.run(executor.async_manual_ev_charging(True, naive_context))

    assert result.applied is False
    assert result.reason == "ev_grid_projection_unavailable"
    assert unavailable_result.applied is False
    assert unavailable_result.reason == "ev_grid_projection_unavailable"
    assert stale_result.reason == "ev_grid_projection_stale"
    assert expired_plan_result.reason == "ev_grid_projection_stale"
    assert future_result.reason == "ev_grid_projection_stale"
    assert unsafe_result.reason == "ev_grid_projection_unsafe"
    assert naive_result.reason == "ev_grid_projection_stale"
    assert hass.services.calls == []
    assert all(outcome.result == OutcomeResult.REJECTED for outcome in executor.store.data["outcomes"])


def test_manual_ev_start_rejects_control_without_safe_stop_path() -> None:
    now = datetime.now(UTC)
    hass = FakeHass({"button.ev_control": "unknown"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_SMART_CHARGING: "button.ev_control"},
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))

    assert result.applied is False
    assert result.reason == "ev_start_control_unsupported,ev_stop_control_unsupported"
    assert executor.ev_start_feedback_expected_until is None
    assert hass.services.calls == []
    assert (
        hass.data.get("ha_energy_planner", {}).get(
            "ev_grid_reservations",
            {},
        )
        == {}
    )
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.REJECTED


def test_successful_manual_ev_start_is_owned_and_restorable() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_charger": "off",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    started = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))

    assert started.applied is True
    assert executor.ev_start_feedback_expected_until is not None
    assert store.data["ownership"]["ev_smart_charging_state"][CONF_EV_CHARGER] == "off"
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}

    restored = asyncio.run(executor.async_restore_safe_state("manual"))

    assert restored.result == OutcomeResult.RESTORED
    assert hass.states.values["input_boolean.ev_charger"] == "off"
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}


def test_manual_ev_start_adopts_and_restores_already_active_charger() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_charger": "on",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    started = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))

    assert started.applied is True
    assert started.reason == "already_in_desired_state"
    assert started.command_sent is False
    assert executor.ev_start_feedback_expected_until is None
    assert store.data["ownership"]["ev_smart_charging_state"] == {
        CONF_EV_CHARGER: "on",
        CONF_EV_CONNECTED: "on",
    }
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}
    assert hass.services.calls == [
        ("persistent_notification", "dismiss", {"notification_id": "ha_energy_planner_ev_interrupted_ev-a"}),
    ]

    restored = asyncio.run(executor.async_restore_safe_state("entry_unload"))

    assert restored.result == OutcomeResult.RESTORED
    assert hass.states.values["switch.ev_charger"] == "on"
    assert all(call[1] != "turn_off" for call in hass.services.calls)
    assert store.data["ownership"] == {}
    reservation = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert reservation["external_baseline"] is True
    assert reservation["retain_when_unloaded"] is True
    assert store.data["ev_grid_reservation"]["active"] is True
    assert store.data["ev_grid_reservation"]["external_baseline"] is True
    assert executor._has_ev_grid_reservation() is False

    other_executor = Executor(
        FakeStore(),
        hass=hass,
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-b",
    )
    reason, _previous = other_executor._reserve_ev_grid_capacity(
        SimpleNamespace(
            kind=ActionKind.EV_START,
            desired_state={"projected_load_kw_now": 7.0},
        ),
        _context(now),
        now,
    )

    assert reason == "multi_ev_grid_import_limit_exceeded"


def test_external_ev_reservation_helper_handles_missing_runtime_state() -> None:
    Executor(FakeStore())._retain_external_ev_grid_reservation()

    hass = FakeHass()
    hass.data = {}
    executor = Executor(FakeStore(), hass=hass, entry_id="ev-a")

    executor._retain_external_ev_grid_reservation()

    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}


def test_manual_ev_uncertain_failure_retains_reservation_and_ownership(
    monkeypatch: object,
) -> None:
    result = SimpleNamespace(
        applied=False,
        reason="ev_charging_confirmation_timeout",
        pre_state={CONF_EV_CHARGER: "off"},
        post_state={CONF_EV_CHARGER: "on"},
        command_sent=True,
        rollback_succeeded=False,
    )

    class UncertainAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_set_charging(self, enabled: bool) -> Any:
            assert enabled is True
            assert store.data["ev_grid_reservation"]["active"] is True
            assert store.data["ownership"][
                "ev_smart_charging_command_entity_id"
            ] == executor_module._ev_command_entity_for_action(
                SimpleNamespace(
                    asset=ActionAsset.EV,
                    kind=ActionKind.EV_START,
                    desired_state={"charging_required_now": True},
                ),
                executor.entry_data,
            )
            return result

    monkeypatch.setattr(executor_module, "EVChargerAdapter", UncertainAdapter)
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "switch.ev_start": "off",
            "button.ev_stop": "unknown",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev_start",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    actual = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))

    assert actual is result
    assert store.data["ownership"]["ev_smart_charging_state"] == result.pre_state
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}
    reservation = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert reservation["retain_when_unloaded"] is True
    assert store.data["control_pause"]["reason"] == "ev_charging_confirmation_timeout"
    assert executor.ev_start_feedback_expected_until is not None
    assert isinstance(store.data["command_rate_limits"]["ev:ev_start"], datetime)
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED
    assert store.data["outcomes"][-1].action_id == "manual_ev_start"

    hass.config_entries = SimpleNamespace(async_entries=lambda domain: [])
    executor._discard_stale_ev_grid_reservations(hass.data["ha_energy_planner"]["ev_grid_reservations"])

    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-a"}


def test_manual_ev_rolled_back_start_clears_provisional_recovery_state(
    monkeypatch: object,
) -> None:
    class RolledBackAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_set_charging(self, enabled: bool) -> Any:
            assert enabled is True
            return SimpleNamespace(
                applied=False,
                reason="ev_charging_confirmation_timeout",
                pre_state={CONF_EV_CHARGER: "off"},
                post_state={CONF_EV_CHARGER: "off"},
                command_sent=True,
                rollback_succeeded=True,
                safe_state_confirmed=True,
            )

    monkeypatch.setattr(
        executor_module,
        "EVChargerAdapter",
        RolledBackAdapter,
    )
    now = datetime.now(UTC)
    hass = FakeHass({"switch.ev_charger": "off"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev_charger"},
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    result = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))

    assert result.rollback_succeeded is True
    assert executor.ev_start_feedback_expected_until is None
    assert store.data["ownership"] == {}
    assert store.data["ev_grid_reservation"] == {"active": False}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}


def test_ev_grid_reservation_counts_load_missing_from_context_projection() -> None:
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )
    context = _context(now)
    context.slots[0].baseline_load_forecast_kw = 8.0
    action = SimpleNamespace(
        kind=ActionKind.EV_START,
        desired_state={"projected_load_kw_now": 7.0},
    )

    reason, previous = executor._reserve_ev_grid_capacity(action, context, now)

    assert reason == "multi_ev_grid_import_limit_exceeded"
    assert previous is None
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}


def test_ev_grid_reservations_keep_only_each_entrys_configured_limit() -> None:
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id=entry_id, runtime_data=object()) for entry_id in ("ev-a", "ev-b", "ev-c", "ev-d")
        ]
    )

    def executor(entry_id: str, limit_kw: float) -> Executor:
        return Executor(
            FakeStore(),
            hass=hass,
            options={
                CONF_EV_CHARGE_RATE_KW: 2.0,
                CONF_GRID_IMPORT_LIMIT_KW: limit_kw,
            },
            entry_id=entry_id,
        )

    def reserve(target: Executor, load_kw: float) -> str | None:
        context = _context(now)
        context.slots[0].baseline_load_forecast_kw = 0.0
        context.slots[0].projected_ev_load_kw = load_kw
        action = SimpleNamespace(
            kind=ActionKind.EV_START,
            desired_state={"projected_load_kw_now": load_kw},
        )
        reason, _previous = target._reserve_ev_grid_capacity(action, context, now)
        return reason

    executor_a = executor("ev-a", 10.0)
    executor_b = executor("ev-b", 8.0)
    executor_c = executor("ev-c", 12.0)
    executor_d = executor("ev-d", 12.0)

    assert reserve(executor_a, 2.0) is None
    assert reserve(executor_b, 2.0) is None
    assert reserve(executor_c, 2.0) is None
    reservations = hass.data["ha_energy_planner"]["ev_grid_reservations"]
    assert reservations["ev-c"]["limit_kw"] == 12.0

    executor_b._release_ev_grid_reservation()

    assert reserve(executor_d, 5.0) is None
    assert set(reservations) == {"ev-a", "ev-c", "ev-d"}


def test_active_ev_reservation_synchronizes_changed_options() -> None:
    now = datetime.now(UTC)
    reservation = {
        "load_kw": 7.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
        "retain_when_unloaded": True,
    }
    hass = FakeHass()
    hass.data = {"ha_energy_planner": {"ev_grid_reservations": {"ev-a": reservation}}}
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        options={
            CONF_EV_CHARGE_RATE_KW: 11.0,
            CONF_GRID_IMPORT_LIMIT_KW: 8.0,
        },
        entry_id="ev-a",
    )

    executor.sync_ev_grid_reservation()
    asyncio.run(executor.async_persist_ev_grid_reservation())

    assert reservation == {
        "load_kw": 11.0,
        "limit_kw": 8.0,
        "reserved_at": now.isoformat(),
        "retain_when_unloaded": True,
    }
    assert store.data["ev_grid_reservation"]["active"] is True
    assert store.data["ev_grid_reservation"]["load_kw"] == 11.0

    executor._release_ev_grid_reservation()
    asyncio.run(executor.async_persist_ev_grid_reservation())

    assert store.data["ev_grid_reservation"] == {"active": False}


def test_ev_grid_reservation_uses_store_persistence_api() -> None:
    class PersistingStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.saved_reservation: dict[str, Any] | None = None

        async def async_save_ev_grid_reservation(
            self,
            reservation: dict[str, Any],
        ) -> None:
            self.saved_reservation = reservation

    store = PersistingStore()
    executor = Executor(store)

    asyncio.run(executor.async_persist_ev_grid_reservation())

    assert store.saved_reservation == {"active": False}


def test_ev_keep_on_command_target_uses_persistent_control() -> None:
    action = SimpleNamespace(desired_state={"keep_charger_on": True})

    assert (
        _ev_command_entity_for_action(
            action,
            {"ev_charger_entity": "switch.ev_control"},
        )
        == "switch.ev_control"
    )


def test_active_ev_reservation_does_not_shrink_from_an_options_change() -> None:
    now = datetime.now(UTC)
    reservation = {
        "load_kw": 11.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
    }
    hass = FakeHass()
    hass.data = {"ha_energy_planner": {"ev_grid_reservations": {"ev-a": reservation}}}
    executor = Executor(
        FakeStore(),
        hass=hass,
        options={
            CONF_EV_CHARGE_RATE_KW: 3.0,
            CONF_GRID_IMPORT_LIMIT_KW: 8.0,
            CONF_PLANNING_INTERVAL_MINUTES: 5,
        },
        entry_id="ev-a",
    )

    executor.sync_ev_grid_reservation()

    assert reservation["load_kw"] == 11.0
    assert reservation["limit_kw"] == 8.0

    context = _context(now)
    context.slots[0].pv_forecast_kw = 20.0
    context.slots[0].baseline_load_forecast_kw = 0.0
    context.slots[0].projected_ev_load_kw = 3.0
    action = SimpleNamespace(
        kind=ActionKind.EV_START,
        desired_state={"projected_load_kw_now": 3.0},
    )

    reason, previous = executor._reserve_ev_grid_capacity(action, context, now)

    assert reason is None
    assert previous is reservation
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]["load_kw"] == 11.0


def test_manual_ev_start_honors_backoff_while_stop_remains_available() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "input_boolean.ev_start": "on",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {}
    store = FakeStore()
    store.data["control_pause"] = {
        "active": True,
        "assets": ["ev"],
        "until": now + timedelta(minutes=10),
        "reason": "ev_charging_confirmation_timeout",
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_start",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )

    start = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))
    store.data["control_pause"] = {}
    store.data["command_rate_limits"] = {"ev:ev_start": now}
    executor.options[CONF_COMMAND_RATE_LIMIT_SECONDS] = 60
    rate_limited_start = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))
    stop = asyncio.run(executor.async_manual_ev_charging(False, None))

    assert start.applied is False
    assert start.reason == "ev_control_paused"
    assert store.data["outcomes"][0].result == OutcomeResult.REJECTED
    assert rate_limited_start.applied is False
    assert rate_limited_start.reason == "device_command_rate_limited"
    assert store.data["outcomes"][1].result == OutcomeResult.REJECTED
    assert stop.applied is True
    assert _without_ev_restore_dismissals(hass) == [
        ("input_boolean", "turn_off", {"entity_id": "input_boolean.ev_start"}),
    ]


def test_scheduled_ev_stop_bypasses_failure_pause_rate_limit_and_daily_cap() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "button.ev_start": "unavailable",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_COMMAND_RATE_LIMIT_SECONDS: 3600,
        CONF_MAX_DAILY_EV_ACTIONS: 1,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_stop",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    store.data["control_pause"] = {
        "active": True,
        "assets": ["ev"],
        "until": now + timedelta(minutes=10),
        "reason": "ev_charging_confirmation_timeout",
    }
    store.data["command_rate_limits"] = {"ev:ev_stop": now}
    store.data["execution_audit"] = [{"asset": "ev", "result": "applied", "attempted_at": now}]
    action = PlanAction(
        action_id="ev-stop",
        plan_id="plan-stop",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_STOP,
        desired_state={"charging_required_now": False},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="plan-stop",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="stop",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = True
    context.input_health = InputHealth.UNSAFE

    asyncio.run(executor.async_evaluate(plan, context))

    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert _without_ev_restore_dismissals(hass) == [
        ("input_boolean", "turn_off", {"entity_id": "input_boolean.ev_stop"}),
    ]
    assert store.data["ownership"] == {}


def test_regular_planner_owned_stop_clears_ownership_and_cannot_restore_on() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_charger": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "on"},
        "ev_smart_charging_command_entity_id": "switch.ev_charger",
        "ev_smart_charging_control_topology": {CONF_EV_CHARGER: "switch.ev_charger"},
    }
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    action = PlanAction(
        action_id="regular-owned-stop",
        plan_id="regular-owned-stop-plan",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={"charging_required_now": False},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="regular-owned-stop-plan",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="regular stop",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = True

    asyncio.run(executor.async_evaluate(plan, context))
    calls_after_stop = _without_ev_restore_dismissals(hass)
    asyncio.run(executor.async_restore_safe_state("entry_unload"))

    assert calls_after_stop == [("switch", "turn_off", {"entity_id": "switch.ev_charger"})]
    assert not any(
        domain == "switch" and service == "turn_on" and data.get("entity_id") == "switch.ev_charger"
        for domain, service, data in hass.services.calls
    )
    assert hass.states.values["switch.ev_charger"] == "off"
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["outcomes"][0].result == OutcomeResult.APPLIED


def test_regular_planner_owned_stop_requires_confirmed_safe_state(
    monkeypatch: object,
) -> None:
    calls = []

    class SupportedDiscovery:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def inspect(self) -> SupportedDiscovery:
            return self

        def for_asset(self, asset: Any) -> Any:
            return SimpleNamespace(supported=True, issues=[])

    class UnconfirmedStopAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_execute(self, action: Any) -> Any:
            calls.append(action)
            return SimpleNamespace(
                applied=True,
                reason="ev_stop_command_accepted",
                pre_state={CONF_EV_CHARGER: "on"},
                post_state={CONF_EV_CHARGER: "off"},
                command_sent=True,
                rollback_succeeded=False,
                safe_state_confirmed=False,
            )

    monkeypatch.setattr(executor_module, "CapabilityDiscovery", SupportedDiscovery)
    monkeypatch.setattr(
        executor_module,
        "EVChargerAdapter",
        UnconfirmedStopAdapter,
    )
    now = datetime.now(UTC)
    reservation = {
        "load_kw": 7.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
    }
    hass = FakeHass()
    hass.data = {"ha_energy_planner": {"ev_grid_reservations": {"ev-a": reservation}}}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    ownership = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "on"},
        "ev_smart_charging_command_entity_id": "switch.ev_charger",
    }
    store.data["ownership"] = ownership
    executor = Executor(
        store,
        hass=hass,
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    action = PlanAction(
        "regular-unconfirmed-stop",
        "regular-unconfirmed-plan",
        now - timedelta(minutes=1),
        now + timedelta(minutes=1),
        ActionAsset.EV,
        ActionKind.EV_STOP,
        {"charging_required_now": False},
        [],
        [],
        None,
        1.0,
    )
    plan = EnergyPlan(
        "regular-unconfirmed-plan",
        now,
        24,
        5,
        "current",
        InputHealth.HEALTHY,
        PlannerMode.ACTIVE_HEALTHY,
        "regular unconfirmed stop",
        1.0,
        None,
        [action],
        [],
    )
    context = _context(now)
    context.ev_connected = True

    asyncio.run(executor.async_evaluate(plan, context))

    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED
    assert store.data["outcomes"][-1].reason == "ev_stop_not_confirmed"
    assert store.data["ownership"] == ownership
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]["retain_when_unloaded"] is True

    # A fresh schedule must not bypass the failure backoff just because this
    # stop lacks the synthetic safety-stop flag.
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now + timedelta(seconds=30))
    retry_action = replace(action, action_id="retry", plan_id="retry")
    retry_plan = replace(plan, plan_id="retry", created_at=now + timedelta(seconds=30), actions=[retry_action])
    asyncio.run(executor.async_evaluate(retry_plan, context))
    assert len(calls) == 1
    assert store.data["outcomes"][-1].reason == "ev_control_paused"


def test_auto_start_stop_backoff_survives_reload_and_does_not_consume_attempts(monkeypatch) -> None:
    from custom_components.ha_energy_planner.ev_adapter import EVCommandResult
    from custom_components.ha_energy_planner.models import to_jsonable

    calls = []

    class FailedStopAdapter:
        def __init__(self, *args, **kwargs):
            pass

        async def async_set_charging(self, enabled):
            calls.append(enabled)
            return EVCommandResult(False, "ev_charging_confirmation_timeout", {}, {}, command_sent=True)

    monkeypatch.setattr(executor_module, "EVChargerAdapter", FailedStopAdapter)
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: clock[0])
    store = FakeStore()
    hass = FakeHass({"switch.ev": "on"})
    kwargs = {"hass": hass, "entry_data": {CONF_EV_CHARGER: "switch.ev"}}
    executor = Executor(store, **kwargs)
    assert not asyncio.run(executor.async_compensate_ev_auto_start(None)).applied
    assert calls == [False]
    # Restore JSON persistence and overwrite the shared pause with another
    # asset. The EV-specific failure timestamp remains authoritative.
    store.data = to_jsonable(store.data)
    store.data["control_pause"] = {"active": True, "assets": ["daikin"]}
    executor = Executor(store, **kwargs)
    for seconds in range(30, 600, 30):
        clock[0] = now + timedelta(seconds=seconds)
        result = asyncio.run(executor.async_compensate_ev_auto_start(None))
        assert result.reason == "ev_control_paused"
        assert not result.command_sent
    assert calls == [False]
    assert len(store.data["outcomes"]) == 1
    # Explicit operator stops retain immediate authority during automatic backoff.
    asyncio.run(executor.async_manual_ev_charging(False, None))
    assert calls == [False, False]
    clock[0] = now + timedelta(minutes=10)
    asyncio.run(executor.async_compensate_ev_auto_start(None))
    assert calls == [False, False, False]


@pytest.mark.parametrize("confirmed_age", [-1, 0, 1, 6])
def test_confirmed_safe_stop_closes_backoff_without_historical_revival(monkeypatch, confirmed_age) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now)
    failure = now - timedelta(minutes=5)
    audit = [
        {
            "asset": "ev",
            "kind": "ev_stop",
            "result": "failed",
            "attempted_at": failure,
            "desired_state": {"ev_safety_stop": True},
        }
    ]
    confirmed = (now - timedelta(minutes=confirmed_age)).replace(tzinfo=None)
    limits = {"ev_safety_stop_failed_at": failure, "ev_safe_stop_confirmed_at": confirmed}
    assert _ev_safety_stop_backoff_active(audit, now, limits=limits) is (confirmed_age in {-1, 6})
    store = FakeStore()
    store.data["execution_audit"] = audit
    store.data["command_rate_limits"] = limits
    executor = Executor(store, hass=FakeHass({"switch.ev": "on"}), entry_data={CONF_EV_CHARGER: "switch.ev"})
    assert asyncio.run(executor.async_manual_ev_charging(False, None)).applied
    assert not _ev_safety_stop_backoff_active(audit, now, limits=store.data["command_rate_limits"])
    assert "ev_safety_stop_failed_at" not in store.data["command_rate_limits"]
    acknowledged = dict(store.data["command_rate_limits"])
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now + timedelta(minutes=1))
    asyncio.run(executor._async_end_ev_exposure(safe_stop_confirmed=True))
    assert store.data["command_rate_limits"] == acknowledged


def test_unowned_scheduled_stop_retry_honors_persisted_failure_backoff() -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    store.data["command_rate_limits"] = {"ev_safety_stop_failed_at": now}
    executor = Executor(store, options={CONF_EV_CONTROL_ENABLED: True})
    for kind in [ActionKind.EV_STOP, ActionKind.EV_SCHEDULE]:
        action = SimpleNamespace(asset=ActionAsset.EV, kind=kind, desired_state={"charging_required_now": False})
        assert executor._control_rejection_reason(action, now) == "ev_control_paused"


@pytest.mark.parametrize("persisted", [False, True])
def test_releasing_ev_policy_preserves_unconfirmed_stop_backoff(monkeypatch, persisted) -> None:
    class StoreWithTelemetry(FakeStore):
        async def async_save_ev_telemetry(self, telemetry):
            self.data["ev_telemetry"] = telemetry

    now = datetime.now(UTC)
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now)
    failure = now - timedelta(minutes=1)
    store = StoreWithTelemetry()
    store.data["execution_audit"] = [
        {
            "asset": "ev",
            "kind": "ev_stop",
            "result": "failed",
            "attempted_at": failure,
            "desired_state": {"ev_safety_stop": True},
        }
    ]
    limits = {"ev_safety_stop_failed_at": failure} if persisted else {}
    store.data["command_rate_limits"] = dict(limits)
    store.data["ownership"] = {"ev_smart_charging_state": {CONF_EV_CHARGER: "off"}}
    store.data["ev_telemetry"] = {"command_exposure": {"at": failure.isoformat(), "cost_per_hour": 1}}
    hass = FakeHass({"switch.ev": "on"})
    executor = Executor(store, hass=hass, entry_data={CONF_EV_CHARGER: "switch.ev"})

    asyncio.run(executor.async_release_ev_policy())

    assert store.data["ownership"] == {}
    assert "command_exposure" not in store.data["ev_telemetry"]
    assert hass.services.calls == []
    assert store.data["command_rate_limits"] == limits
    assert _ev_safety_stop_backoff_active(store.data["execution_audit"], now, limits=limits)
    result = asyncio.run(executor.async_compensate_ev_auto_start(None))
    assert result.reason == "ev_control_paused"
    assert not result.command_sent


def test_unhealthy_plan_stops_and_releases_planner_owned_ev_power() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "off",
            "button.ev_start": "unavailable",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "off",
        },
        "ev_smart_charging_command_entity_id": "button.ev_start",
    }
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "input_boolean.ev_stop",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    plan = EnergyPlan(
        plan_id="unsafe-plan",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="unsafe",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    context = _context(now)
    context.input_health = InputHealth.UNSAFE

    asyncio.run(executor.async_evaluate(plan, context))

    assert _without_ev_restore_dismissals(hass)[0] == (
        "input_boolean",
        "turn_off",
        {"entity_id": "input_boolean.ev_stop"},
    )
    assert _without_ev_restore_dismissals(hass)[1][0:2] == ("persistent_notification", "create")
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].desired_state["input_health_safety_stop"] is True

    asyncio.run(executor.async_evaluate(plan, context))

    assert len(_without_ev_restore_dismissals(hass)) == 2
    assert len(store.data["outcomes"]) == 1


def test_unrelated_degraded_inputs_do_not_stop_planner_owned_ev_power() -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    store.data["ownership"] = {"ev_smart_charging_state": {"switch.ev": "on"}}
    executor = Executor(store)
    context = _context(now)
    context.input_health = InputHealth.DEGRADED
    context.input_issues = ["occupancy_unknown", "daikin_climate_unavailable"]
    plan = SimpleNamespace(
        plan_id="degraded-plan",
        created_at=now,
        interval_minutes=5,
        input_issues=[],
    )

    assert executor._owned_ev_safety_stop(plan, context) is None

    context.input_issues = ["ev_soc_unavailable"]
    safety_stop = executor._owned_ev_safety_stop(plan, context)
    assert safety_stop is not None
    assert safety_stop.desired_state["input_health_safety_stop"] is True


@pytest.mark.parametrize(
    ("source", "issue"),
    [
        (
            CONF_AMBER_IMPORT_PRICE,
            "amber_import_price_entity_forecast_coverage_degraded",
        ),
        (CONF_PV_FORECAST, "pv_forecast_entity_forecast_coverage_degraded"),
    ],
)
def test_ev_relevant_low_confidence_stops_planner_owned_ev_power(
    source: str,
    issue: str,
) -> None:
    now = datetime.now(UTC)
    store = FakeStore()
    store.data["ownership"] = {"ev_smart_charging_state": {"switch.ev": "on"}}
    executor = Executor(store, options=dict(DEFAULT_OPTIONS))
    context = _context(now)
    context.input_health = InputHealth.DEGRADED
    context.input_issues = [issue]
    context.forecast_confidence_by_source = {source: 0.4}
    plan = SimpleNamespace(
        plan_id="degraded-plan",
        created_at=now,
        interval_minutes=5,
        input_issues=[],
    )

    safety_stop = executor._owned_ev_safety_stop(plan, context)

    assert safety_stop is not None
    assert safety_stop.desired_state["charging_reason"] == "ev_input_health_safety_stop"
    assert safety_stop.desired_state["input_health_safety_stop"] is True


def test_grid_degraded_plan_replaces_owned_ev_start_with_safety_stop() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "off",
            "button.ev_start": "unknown",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "unknown",
        },
        "ev_smart_charging_command_entity_id": "button.ev_start",
    }
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "input_boolean.ev_stop",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    action = PlanAction(
        action_id="ev-start",
        plan_id="grid-degraded-plan",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={
            "charging_required_now": True,
            "projected_load_kw_now": 7.0,
        },
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="grid-degraded-plan",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="grid limit exceeded",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
        input_issues=["grid_import_limit_exceeded"],
    )
    context = _context(now)
    context.ev_connected = True

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [("input_boolean", "turn_off", {"entity_id": "input_boolean.ev_stop"})]
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].desired_state["charging_reason"] == "ev_grid_import_limit_exceeded_safety_stop"


def test_disabled_ev_control_safely_reconciles_interrupted_restore() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "off",
            "button.ev_start": "unknown",
            "input_boolean.ev_stop": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "unknown",
        },
        "ev_smart_charging_command_entity_id": "button.ev_start",
    }
    enabled_options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "input_boolean.ev_stop",
        },
        options=enabled_options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    executor.options = {**enabled_options, CONF_EV_CONTROL_ENABLED: False}
    action = PlanAction(
        action_id="ev-start",
        plan_id="ev-control-disabled-plan",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={
            "charging_required_now": True,
            "projected_load_kw_now": 7.0,
        },
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="ev-control-disabled-plan",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="EV control disabled",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = True

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [("input_boolean", "turn_off", {"entity_id": "input_boolean.ev_stop"})]
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].desired_state["charging_reason"] == "ev_control_disabled_safety_stop"


def test_disconnected_ev_retains_capacity_when_safety_stop_fails(
    monkeypatch: object,
) -> None:
    now = datetime.now(UTC)

    class SupportedDiscovery:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def inspect(self) -> SupportedDiscovery:
            return self

        def for_asset(self, asset: Any) -> Any:
            return SimpleNamespace(supported=True, issues=[])

    class FailedStopAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_execute(self, action: Any) -> Any:
            return SimpleNamespace(
                applied=False,
                reason="ev_stop_failed",
                pre_state={"input_boolean.ev_stop": "on"},
                post_state={"input_boolean.ev_stop": "on"},
                command_sent=True,
                rollback_succeeded=False,
            )

    monkeypatch.setattr(executor_module, "CapabilityDiscovery", SupportedDiscovery)
    monkeypatch.setattr(executor_module, "EVChargerAdapter", FailedStopAdapter)
    reservation = {
        "load_kw": 7.0,
        "limit_kw": 9.0,
        "reserved_at": now.isoformat(),
    }
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": reservation,
                "ev-b": {
                    "load_kw": 3.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                },
            },
            "ev_grid_shedding_entry_id": "ev-a",
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id=entry_id, runtime_data=object()) for entry_id in ("ev-a", "ev-b")
        ]
    )
    store = FakeStore()
    ownership = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "off",
        },
        "ev_smart_charging_command_entity_id": "button.ev_start",
    }
    store.data["ownership"] = ownership
    store.data["execution_audit"] = [
        {
            "asset": "ev",
            "kind": "ev_stop",
            "result": "failed",
            "attempted_at": now - timedelta(minutes=20 - index),
            "desired_state": {"ev_safety_stop": True},
        }
        for index in range(2)
    ]
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
    }
    executor = Executor(
        store,
        hass=hass,
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    plan = EnergyPlan(
        plan_id="disconnected-stop-failed",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="disconnected",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = False

    asyncio.run(executor.async_evaluate(plan, context))

    retained = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert retained["load_kw"] == 7.0
    assert retained["retain_when_unloaded"] is True
    assert store.data["ownership"] == ownership
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED
    pause_until = store.data["control_pause"]["until"]
    assert store.data["control_pause"]["safety_stop_failure"] is True
    assert pause_until - datetime.now(UTC) > timedelta(hours=23)
    retry_limits = store.data["command_rate_limits"]
    assert isinstance(retry_limits["ev_safety_stop_failed_at"], datetime)
    assert retry_limits["ev_safety_stop_blocked_until"] - datetime.now(UTC) > timedelta(hours=23)
    assert "ev_grid_shedding_entry_id" not in hass.data["ha_energy_planner"]

    outcome_count = len(store.data["outcomes"])
    retry_plan = replace(plan, plan_id="disconnected-stop-paused")
    asyncio.run(executor.async_evaluate(retry_plan, context))
    assert len(store.data["outcomes"]) == outcome_count

    executor_b = Executor(FakeStore(), hass=hass, entry_id="ev-b")
    context_b = _context(now)
    context_b.slots[0].baseline_load_forecast_kw = 0.0
    context_b.slots[0].pv_forecast_kw = 0.0
    context_b.slots[0].projected_ev_load_kw = 3.0
    assert executor_b._ev_reservation_safety_issue(context_b) == "multi_ev_grid_import_limit_exceeded"
    assert hass.data["ha_energy_planner"]["ev_grid_shedding_entry_id"] == "ev-b"


def test_compensated_owned_safety_stop_clears_ownership_and_capacity() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "unavailable",
            "switch.ev_charger": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                }
            }
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
        "ev_smart_charging_command_entity_id": "switch.ev_charger",
    }
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
        CONF_EV_CONFIRMATION_RETRIES: 0,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev_charger",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    plan = EnergyPlan(
        plan_id="compensated-safety-stop",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="unsafe",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    context = _context(now)
    context.input_health = InputHealth.UNSAFE

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [
        ("switch", "turn_off", {"entity_id": "switch.ev_charger"}),
        ("switch", "turn_off", {"entity_id": "switch.ev_charger"}),
    ]
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert "control_pause" not in store.data
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].reason == "ev_safe_stop_compensated"


def test_owned_safety_stop_uses_persisted_topology_after_reconfigure() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "switch.old_charger": "on",
            "switch.new_charger": "on",
        }
    )
    hass.data = {"ha_energy_planner": {"ev_grid_reservations": {}}}
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off"},
        "ev_smart_charging_command_entity_id": "switch.old_charger",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGER: "switch.old_charger",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.new_charger"},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
        },
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    plan = EnergyPlan(
        plan_id="old-topology-safety-stop",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="unsafe",
        health=InputHealth.UNSAFE,
        mode=PlannerMode.ACTIVE_DEGRADED,
        summary="unsafe",
        confidence=0.0,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    context = _context(now)
    context.input_health = InputHealth.UNSAFE

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [("switch", "turn_off", {"entity_id": "switch.old_charger"})]
    assert hass.states.values["switch.old_charger"] == "off"
    assert hass.states.values["switch.new_charger"] == "on"
    assert store.data["ownership"] == {}


def test_recovered_reservation_stops_provisional_topology_before_new_start() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "switch.old_charger": "on",
            "switch.new_charger": "off",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                },
            },
        },
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    # This is the durable state possible after a service command is accepted
    # but before its pre-state snapshot can be committed as full ownership.
    store.data["ownership"] = {
        "ev_smart_charging_command_entity_id": "switch.old_charger",
        "ev_smart_charging_control_topology": {
            CONF_EV_CHARGER: "switch.old_charger",
        },
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.new_charger"},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_EV_CHARGE_RATE_KW: 7.0,
            CONF_GRID_IMPORT_LIMIT_KW: 10.0,
        },
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    action = PlanAction(
        action_id="new-topology-start",
        plan_id="recovered-reservation",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={
            "charging_required_now": True,
            "projected_load_kw_now": 7.0,
        },
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="recovered-reservation",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="recover provisional EV command",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = True
    context.slots[0].projected_ev_load_kw = 7.0

    manual_start = asyncio.run(executor.async_manual_ev_charging(True, context))

    assert manual_start.applied is False
    assert manual_start.reason == "ev_recovery_stop_required"
    assert _device_calls(hass) == []

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [("switch", "turn_off", {"entity_id": "switch.old_charger"})]
    assert hass.states.values["switch.old_charger"] == "off"
    assert hass.states.values["switch.new_charger"] == "off"
    assert store.data["ownership"] == {}
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"] == {}
    assert store.data["outcomes"][-1].desired_state["charging_reason"] == "ev_recovered_reservation_safety_stop"
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert store.data["outcomes"][-1].service_target == "switch.old_charger"


def test_existing_multi_ev_limit_conflict_sheds_owned_reservation() -> None:
    now = datetime.now(UTC)
    hass = FakeHass(
        {
            "binary_sensor.ev_a_charging": "off",
            "button.ev_a_start": "unknown",
            "input_boolean.ev_a_stop": "on",
        }
    )
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 9.0,
                    "reserved_at": (now - timedelta(minutes=2)).isoformat(),
                },
                "ev-b": {
                    "load_kw": 3.0,
                    "limit_kw": 10.0,
                    "reserved_at": (now - timedelta(minutes=1)).isoformat(),
                },
            },
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id=entry_id, runtime_data=object()) for entry_id in ("ev-a", "ev-b")
        ]
    )
    store = FakeStore()
    store.data["ownership"] = {
        "ev_smart_charging_state": {
            CONF_EV_CHARGER: "unknown",
        },
        "ev_smart_charging_command_entity_id": "button.ev_a_start",
    }
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_EV_CHARGE_RATE_KW: 7.0,
        CONF_GRID_IMPORT_LIMIT_KW: 9.0,
    }
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGING: "binary_sensor.ev_a_charging",
            CONF_EV_CHARGER: "input_boolean.ev_a_stop",
        },
        options=options,
        entry_id="ev-a",
    )
    _arm_store(store, executor)
    action = PlanAction(
        action_id="ev-a-continue",
        plan_id="multi-ev-over-limit",
        execute_not_before=now - timedelta(minutes=1),
        execute_not_after=now + timedelta(minutes=1),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={
            "charging_required_now": True,
            "projected_load_kw_now": 7.0,
        },
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    plan = EnergyPlan(
        plan_id="multi-ev-over-limit",
        created_at=now,
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="shared limit changed",
        confidence=1.0,
        estimated_daily_cost=None,
        actions=[action],
        preview=[],
    )
    context = _context(now)
    context.ev_connected = True
    context.slots[0].baseline_load_forecast_kw = 0.0
    context.slots[0].pv_forecast_kw = 0.0
    context.slots[0].projected_ev_load_kw = 7.0

    asyncio.run(executor.async_evaluate(plan, context))

    assert _device_calls(hass) == [
        (
            "input_boolean",
            "turn_off",
            {"entity_id": "input_boolean.ev_a_stop"},
        )
    ]
    assert set(hass.data["ha_energy_planner"]["ev_grid_reservations"]) == {"ev-b"}
    assert store.data["ownership"] == {}
    assert store.data["outcomes"][-1].result == OutcomeResult.APPLIED
    assert (
        store.data["outcomes"][-1].desired_state["charging_reason"]
        == "ev_multi_ev_grid_import_limit_exceeded_safety_stop"
    )
    assert "ev_grid_shedding_entry_id" not in hass.data["ha_energy_planner"]


def test_multi_ev_limit_conflict_claims_only_one_shedding_entry() -> None:
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 9.0,
                    "reserved_at": now.isoformat(),
                },
                "ev-b": {
                    "load_kw": 3.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                },
            },
            "ev_grid_shedding_entry_id": "missing-entry",
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id=entry_id, runtime_data=object()) for entry_id in ("ev-a", "ev-b")
        ]
    )
    executor_a = Executor(FakeStore(), hass=hass, entry_id="ev-a")
    executor_b = Executor(FakeStore(), hass=hass, entry_id="ev-b")
    context_a = _context(now)
    context_a.slots[0].baseline_load_forecast_kw = 0.0
    context_a.slots[0].pv_forecast_kw = 0.0
    context_a.slots[0].projected_ev_load_kw = 7.0
    context_b = _context(now)
    context_b.slots[0].baseline_load_forecast_kw = 0.0
    context_b.slots[0].pv_forecast_kw = 0.0
    context_b.slots[0].projected_ev_load_kw = 3.0

    assert executor_a._ev_grid_shedding_claim() is None
    assert executor_a._ev_reservation_safety_issue(context_a) == "multi_ev_grid_import_limit_exceeded"
    assert executor_b._ev_reservation_safety_issue(context_b) is None
    assert hass.data["ha_energy_planner"]["ev_grid_shedding_entry_id"] == "ev-a"

    executor_a._release_ev_grid_reservation()

    assert "ev_grid_shedding_entry_id" not in hass.data["ha_energy_planner"]
    assert executor_b._ev_reservation_safety_issue(context_b) is None


def test_loaded_ev_can_replace_unloaded_retained_shedding_claim() -> None:
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 7.0,
                    "limit_kw": 9.0,
                    "reserved_at": now.isoformat(),
                    "retain_when_unloaded": True,
                },
                "ev-b": {
                    "load_kw": 3.0,
                    "limit_kw": 10.0,
                    "reserved_at": now.isoformat(),
                },
            },
            "ev_grid_shedding_entry_id": "ev-a",
        },
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id="ev-a", runtime_data=None),
            SimpleNamespace(entry_id="ev-b", runtime_data=object()),
        ]
    )
    executor = Executor(FakeStore(), hass=hass, entry_id="ev-b")
    context = _context(now)
    context.slots[0].baseline_load_forecast_kw = 0.0
    context.slots[0].pv_forecast_kw = 0.0
    context.slots[0].projected_ev_load_kw = 3.0

    assert executor._ev_grid_shedding_claim() is None
    assert executor._ev_reservation_safety_issue(context) == "multi_ev_grid_import_limit_exceeded"
    assert hass.data["ha_energy_planner"]["ev_grid_shedding_entry_id"] == "ev-b"


def test_single_ev_reservation_detects_tightened_import_limit() -> None:
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": {
                    "load_kw": 11.0,
                    "limit_kw": 8.0,
                    "reserved_at": now.isoformat(),
                },
            },
        },
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    executor = Executor(FakeStore(), hass=hass, entry_id="ev-a")
    context = _context(now)
    context.slots[0].baseline_load_forecast_kw = 0.0
    context.slots[0].pv_forecast_kw = 0.0
    # The current plan reflects a reduced 3 kW option, but the running charger
    # still owns the persisted 11 kW high-watermark until a confirmed stop.
    context.slots[0].projected_ev_load_kw = 3.0

    assert executor._ev_reservation_safety_issue(context) == "grid_import_limit_exceeded"
    assert hass.data["ha_energy_planner"]["ev_grid_shedding_entry_id"] == "ev-a"


def test_ev_reservation_safety_issue_ignores_incomplete_or_safe_evidence() -> None:
    now = datetime.now(UTC)
    context = _context(now)
    executor = Executor(FakeStore(), entry_id="ev-a")

    assert executor._ev_reservation_safety_issue(context) is None

    hass = FakeHass()
    hass.data = {"ha_energy_planner": {"ev_grid_reservations": {}}}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id=entry_id, runtime_data=object()) for entry_id in ("ev-a", "ev-b")
        ]
    )
    executor.hass = hass

    assert executor._ev_reservation_safety_issue(context) is None

    hass.data["ha_energy_planner"]["ev_grid_reservations"] = {
        "ev-a": {
            "load_kw": 2.0,
            "limit_kw": 10.0,
            "reserved_at": now.isoformat(),
        },
        "ev-b": {
            "load_kw": 1.0,
            "limit_kw": 10.0,
            "reserved_at": now.isoformat(),
        },
    }
    context.slots[0].baseline_load_forecast_kw = None
    context.slots[0].pv_forecast_kw = None

    assert executor._ev_reservation_safety_issue(context) is None

    context.slots[0].baseline_load_forecast_kw = 1.0
    context.slots[0].pv_forecast_kw = 0.0
    context.slots[0].projected_ev_load_kw = 2.0

    assert executor._ev_reservation_safety_issue(context) is None


def test_ev_grid_reservation_reconciles_failed_commands(monkeypatch: object) -> None:
    now = datetime.now(UTC)

    class SupportedDiscovery:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def inspect(self) -> SupportedDiscovery:
            return self

        def for_asset(self, asset: Any) -> Any:
            return SimpleNamespace(supported=True, issues=[])

    monkeypatch.setattr(executor_module, "CapabilityDiscovery", SupportedDiscovery)

    def execute(
        *,
        kind: ActionKind,
        command_sent: bool,
        rollback_succeeded: bool | None,
        previous: dict[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        result = SimpleNamespace(
            applied=False,
            reason="ev_failed",
            pre_state={},
            post_state={},
            command_sent=command_sent,
            rollback_succeeded=rollback_succeeded,
        )

        class FailedAdapter:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def async_execute(self, action: Any) -> Any:
                if action.kind != ActionKind.EV_STOP:
                    assert store.flush_count == 1
                    assert store.data["ev_grid_reservation"]["active"] is True
                    assert store.data["ownership"].get(
                        "ev_smart_charging_control_topology"
                    ) == executor_module._ev_control_topology(executor.entry_data)
                return result

        monkeypatch.setattr(executor_module, "EVChargerAdapter", FailedAdapter)
        hass = FakeHass()
        reservations = {"ev-a": previous} if previous is not None else {}
        hass.data = {"ha_energy_planner": {"ev_grid_reservations": reservations}}
        hass.config_entries = SimpleNamespace(
            async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
        )
        store = FakeStore()
        executor = Executor(
            store,
            hass=hass,
            options={
                **DEFAULT_OPTIONS,
                "planner_enabled": True,
                "dry_run": False,
                CONF_EV_CONTROL_ENABLED: True,
                CONF_EV_CHARGE_RATE_KW: 7.0,
                CONF_GRID_IMPORT_LIMIT_KW: 10.0,
            },
            entry_id="ev-a",
        )
        _arm_store(store, executor)
        action = PlanAction(
            "ev",
            "plan",
            now - timedelta(minutes=1),
            now + timedelta(minutes=1),
            ActionAsset.EV,
            kind,
            {"charging_required_now": kind != ActionKind.EV_STOP},
            [],
            [],
            None,
            1.0,
        )
        plan = EnergyPlan(
            "plan",
            now,
            24,
            5,
            "current",
            InputHealth.HEALTHY,
            PlannerMode.ACTIVE_HEALTHY,
            "test",
            1.0,
            None,
            [action],
            [],
        )
        context = _context(now)
        context.ev_connected = True
        context.slots[0].projected_ev_load_kw = 7.0

        asyncio.run(executor.async_evaluate(plan, context))

        return reservations

    prior = {"load_kw": 6.0, "limit_kw": 10.0, "reserved_at": now.isoformat()}
    assert (
        execute(
            kind=ActionKind.EV_START,
            command_sent=True,
            rollback_succeeded=True,
            previous=None,
        )
        == {}
    )
    assert (
        execute(
            kind=ActionKind.EV_START,
            command_sent=False,
            rollback_succeeded=None,
            previous=None,
        )
        == {}
    )
    assert execute(
        kind=ActionKind.EV_START,
        command_sent=False,
        rollback_succeeded=None,
        previous=prior,
    ) == {"ev-a": prior}
    assert execute(
        kind=ActionKind.EV_STOP,
        command_sent=False,
        rollback_succeeded=False,
        previous=prior,
    ) == {"ev-a": prior}


def test_ev_grid_reservation_defensive_branches() -> None:
    now = datetime.now(UTC)
    action = PlanAction(
        "ev",
        "plan",
        now,
        now,
        ActionAsset.EV,
        ActionKind.EV_SCHEDULE,
        {"charging_required_now": True},
        [],
        [],
        None,
        1.0,
    )
    previous = {"load_kw": 6.0, "limit_kw": 10.0, "reserved_at": now.isoformat()}
    other = {"load_kw": 3.0, "limit_kw": 10.0, "reserved_at": now.isoformat()}
    retained = {
        "load_kw": 2.0,
        "limit_kw": 10.0,
        "reserved_at": now.isoformat(),
        "retain_when_unloaded": True,
    }
    hass = FakeHass()
    hass.data = {
        "ha_energy_planner": {
            "ev_grid_reservations": {
                "ev-a": previous,
                "ev-b": other,
                "retained": retained,
                "stale": other,
            }
        }
    }
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [
            SimpleNamespace(entry_id="ev-a", runtime_data=object()),
            SimpleNamespace(entry_id="ev-b", runtime_data=object()),
        ]
    )
    executor = Executor(
        FakeStore(),
        hass=hass,
        options={CONF_EV_CHARGE_RATE_KW: 7.0, CONF_GRID_IMPORT_LIMIT_KW: 10.0},
        entry_id="ev-a",
    )
    unavailable = _context(now)
    unavailable.slots[0].baseline_load_forecast_kw = None
    unavailable.slots[0].pv_forecast_kw = None

    missing_reason, missing_previous = executor._reserve_ev_grid_capacity(
        action,
        None,
        now,
    )
    reason, restored = executor._reserve_ev_grid_capacity(action, unavailable, now)

    assert missing_reason == "ev_grid_projection_unavailable"
    assert missing_previous == previous
    assert reason == "multi_ev_grid_projection_unavailable"
    assert restored == previous
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"] == previous
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["retained"] == retained
    assert "stale" not in hass.data["ha_energy_planner"]["ev_grid_reservations"]

    constrained = _context(now)
    constrained.slots[0].projected_ev_load_kw = 7.0
    reason, restored = executor._reserve_ev_grid_capacity(action, constrained, now)

    assert reason == "multi_ev_grid_import_limit_exceeded"
    assert restored == previous

    no_entries_hass = FakeHass()
    no_entries_hass.data = {}
    no_entries_executor = Executor(FakeStore(), hass=no_entries_hass, entry_id="ev-a")
    no_entries_executor._discard_stale_ev_grid_reservations({})
    no_entries_executor._retain_ev_grid_reservation_when_unloaded()
    no_entries_executor.sync_ev_grid_reservation()
    Executor(FakeStore(), hass=no_entries_hass).sync_ev_grid_reservation()
    bad_domain_hass = FakeHass()
    bad_domain_hass.data = {"ha_energy_planner": []}
    bad_domain_executor = Executor(FakeStore(), hass=bad_domain_hass)
    assert bad_domain_executor._ev_grid_reservations() is None
    assert bad_domain_executor._ev_grid_shedding_claim() is None

    assert executor_module._ev_action_wants_power(action) is True
    action.desired_state["charging_required_now"] = False
    assert executor_module._ev_action_wants_power(action) is False
    legacy_controls = {
        CONF_EV_CHARGER: "switch.ev_start",
    }
    assert _service_target_for_action(action, legacy_controls) == "switch.ev_start"
    action.desired_state.pop("charging_required_now")
    assert executor_module._ev_action_wants_power(action) is True
    assert _service_target_for_action(action, legacy_controls) == "switch.ev_start"
    assert _ev_command_entity_for_action(action, legacy_controls) == "switch.ev_start"
    action.kind = ActionKind.SET_HVAC
    assert executor_module._ev_action_wants_power(action) is False
    assert executor_module._positive_float("bad") == 0.0
    assert executor_module._positive_float(float("nan")) == 0.0

    action.kind = ActionKind.EV_START
    action.desired_state["charging_required_now"] = True
    executor._reconcile_ev_grid_reservation(
        action,
        SimpleNamespace(
            applied=False,
            command_sent=False,
            rollback_succeeded=None,
        ),
        previous,
    )
    assert hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"] == previous

    executor.store.data["ownership"] = []
    assert executor._owned_ev_control_topology() is None
    executor.store.data["ownership"] = {"ev_smart_charging_state": {CONF_EV_CHARGER: "off"}}
    assert (
        asyncio.run(
            executor._async_save_provisional_ev_ownership(
                action,
                {CONF_EV_CHARGER: "switch.ev"},
            )
        )
        is False
    )
    assert executor.ev_start_feedback_expected_until is None
    executor._expect_ev_start_feedback()
    assert executor.ev_start_feedback_expected_until is not None
    asyncio.run(executor._async_clear_provisional_ev_ownership())
    assert executor.ev_start_feedback_expected_until is None
    assert executor.store.data["ownership"] == {"ev_smart_charging_state": {CONF_EV_CHARGER: "off"}}


def test_enphase_interrupted_command_is_restored_by_targeted_disable() -> None:
    async def run() -> None:
        now = datetime.now(UTC)
        hass = FakeHass({"select.enphase": "Custom Baseline"})
        store = FakeStore()
        executor = Executor(
            store,
            hass=hass,
            entry_data={CONF_ENPHASE_PROFILE: "select.enphase", CONF_ENPHASE_AI_PROFILE: "AI Optimisation"},
            options={CONF_ENPHASE_CONTROL_ENABLED: True},
        )
        _arm_store(store, executor)
        action = PlanAction(
            "profile",
            "plan",
            now - timedelta(minutes=1),
            now + timedelta(minutes=1),
            ActionAsset.ENPHASE,
            ActionKind.SET_PROFILE,
            {"profile": "Self Consumption"},
            [],
            [],
            1.0,
            1.0,
        )
        plan = EnergyPlan(
            "plan",
            now,
            24,
            5,
            "current",
            InputHealth.HEALTHY,
            PlannerMode.ACTIVE_HEALTHY,
            "test",
            1.0,
            None,
            [action],
            [],
        )
        original = hass.services.async_call

        async def accepted_then_cancelled(
            domain: str, service: str, data: dict[str, Any], blocking: bool = False
        ) -> None:
            assert store.flush_count == 1
            await original(domain, service, data, blocking)
            raise asyncio.CancelledError

        hass.services.async_call = accepted_then_cancelled
        with pytest.raises(asyncio.CancelledError):
            await executor.async_evaluate(plan)
        assert hass.states.values["select.enphase"] == "Self Consumption"
        assert store.data["ownership"]["enphase_profile"] == "Custom Baseline"
        attempts = dict(store.data["command_rate_limits"])
        assert set(attempts) == {"enphase:set_profile"}
        hass.services.async_call = original
        restored = await executor.async_restore_device_control("enphase", "enphase_control_disabled")
        assert restored.result == OutcomeResult.RESTORED
        assert hass.states.values["select.enphase"] == "Custom Baseline"
        assert "enphase_profile" not in store.data["ownership"]

        # An observed no-op does not acquire ownership or consume command limits.
        action.desired_state["profile"] = "Custom Baseline"
        await executor.async_evaluate(plan)
        assert store.data["outcomes"][-1].result == OutcomeResult.SKIPPED
        assert "enphase_profile" not in store.data["ownership"]
        assert store.data["command_rate_limits"] == attempts

    asyncio.run(run())


@pytest.mark.parametrize("applied", [True, False])
def test_hvac_transaction_manual_change_discards_committed_baseline(applied: bool) -> None:
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    previous = {
        "hvac_control": {
            "main_state": {"hvac_mode": "heat", "target_temperature": 20},
            "main_state_committed": True,
            "zone_states": {"switch.zone": "off"},
        }
    }
    transaction = HVACOwnershipTransaction(previous, datetime.now(UTC))
    provisional = transaction.prepare({"phase": "peak_coast"}, {}, {}, {})
    result = transaction.complete(
        HVACCommandResult(applied, "manual_change", {}, {}, {}, rollback_succeeded=True),
        provisional,
        {"phase": "peak_coast"},
        main_state_superseded=True,
        superseded_zone_entity_ids=set(),
    )
    assert result is not None
    control = result["hvac_control"]
    assert "main_state" not in control
    assert "main_state_committed" not in control
    assert control["zone_states"] == {"switch.zone": "off"}


def test_hvac_rollback_enrichment_preserves_original_cycle_baseline() -> None:
    store = FakeStore()
    original = {"hvac_mode": "off", "target_temperature": 20}
    store.data["ownership"] = {"hvac_control": {"main_state": original}}
    executor = Executor(store)
    asyncio.run(
        executor._async_persist_provisional_hvac_main_state(
            {
                "hvac_mode": "off",
                "target_temperature": 24,
                "rollback_hvac_mode_changed": True,
                "rollback_active_hvac_mode": "cool",
            }
        )
    )
    expected = {**original, "rollback_hvac_mode_changed": True, "rollback_active_hvac_mode": "cool"}
    assert store.data["ownership"]["hvac_control"]["main_state"] == expected
    # A second phase must not replace either the original target or the
    # remembered mode that startup recovery would read after a crash.
    asyncio.run(
        executor._async_persist_provisional_hvac_main_state(
            {
                "hvac_mode": "off",
                "target_temperature": 25,
                "rollback_hvac_mode_changed": True,
                "rollback_active_hvac_mode": "heat",
            }
        )
    )
    assert store.data["ownership"]["hvac_control"]["main_state"] == expected
    assert store.flush_count == 2


@pytest.mark.parametrize("superseded", [False, True])
@pytest.mark.parametrize("matching", [False, True])
def test_failed_acquisition_recovery_progress_only_merges_matching_owned_baselines(superseded, matching):
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    baseline = {"hvac_mode": "off", "target_temperature": 19, "rollback_active_hvac_mode": "heat"}
    previous = {"hvac_control": {"main_state": baseline, "zone_states": {"climate.zone": {"target_temperature": 20}}}}
    pending = {**baseline, "zone_recovery_attempted": True, "recovery_version": 1}
    if not matching:
        pending["target_temperature"] = 24
        pending["rollback_active_hvac_mode"] = "cool"
    failed = HVACCommandResult(
        False,
        "hvac_acquisition_rollback_failed",
        {},
        {},
        {},
        rollback_succeeded=False,
        saved_zone_states=previous["hvac_control"]["zone_states"],
        saved_main_state=pending,
    )
    result = HVACOwnershipTransaction(previous, datetime.now(UTC)).complete(
        failed, previous, {}, main_state_superseded=superseded, superseded_zone_entity_ids=set()
    )
    restored = result["hvac_control"]
    assert restored["zone_states"] == previous["hvac_control"]["zone_states"]
    if superseded:
        assert "main_state" not in restored
    else:
        assert restored["main_state"] == (pending if matching else baseline)
    assert previous["hvac_control"]["main_state"] == baseline


def test_ev_action_limit_notification_explains_configuration():
    now = datetime.now(UTC)
    action = PlanAction(
        action_id="ev",
        plan_id="plan",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "infeasible": True,
            "target_soc_percent": 100,
            "ready_by": "08:00",
            "optimization": {
                "search_status": "ev_daily_action_cap_reached",
                "remaining_actions": 1,
                "action_limit": 10,
            },
        },
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    hass = FakeHass()
    executor = Executor(
        FakeStore(),
        hass=hass,
        entry_data={},
        options={**DEFAULT_OPTIONS, CONF_EV_CONTROL_ENABLED: True},
    )
    asyncio.run(executor._async_notify_ev_infeasible(action))
    notification = hass.services.calls[-1][2]
    assert notification["title"] == "Energy Planner EV action limit reached"
    assert "Remaining actions: 1; configured limit: 10" in notification["message"]
    assert "Maximum daily EV actions" in notification["message"]
    assert "could reach the target" in notification["message"]


def test_confirmed_climate_phase_start_is_stable_until_phase_changes():
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    start = datetime.now(UTC)
    result = HVACCommandResult(True, "hvac_action_applied", {}, {}, {})
    saved = {"hvac_control": {"main_state": {"hvac_mode": "off"}}}
    for offset, phase in ((0, "preconditioning"), (5, "preconditioning"), (10, "peak_coast"), (15, "peak_coast")):
        at = start + timedelta(minutes=offset)
        transaction = HVACOwnershipTransaction(saved, at)
        provisional = transaction.prepare({"phase": phase}, {}, {}, {})
        saved = transaction.complete(
            result, provisional, {"phase": phase}, main_state_superseded=False, superseded_zone_entity_ids=set()
        )
        assert saved["hvac_control"]["phase_started_at"] == start + timedelta(minutes=10 if offset >= 10 else 0)


def test_compact_action_ledger_does_not_bypass_safety_stop_retry_cap():
    now = datetime.now(UTC)
    store = FakeStore()
    failed = {
        "asset": "ev",
        "kind": "ev_stop",
        "result": "failed",
        "attempted_at": (now - timedelta(hours=1)).isoformat(),
        "desired_state": {"ev_safety_stop": True},
    }
    store.data["execution_audit"] = [failed] * 3
    store.data["action_attempts"] = [{k: v for k, v in failed.items() if k != "desired_state"}] * 3
    executor = Executor(store)
    action = SimpleNamespace(
        asset=ActionAsset.EV,
        kind=ActionKind.EV_STOP,
        desired_state={"ev_safety_stop": True, "owned_ev_safety_stop": True},
    )
    assert executor._control_rejection_reason(action, now) == "ev_safety_stop_retry_limit_reached"


def test_charge_now_bypasses_price_ceiling_with_a_timer_but_not_target_or_capacity() -> None:
    now = datetime.now(UTC)
    hass = FakeHass({"binary_sensor.ev_connected": "on", "input_boolean.ev_charger": "off"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    store = FakeStore()
    deadlines = []
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
        },
        options={
            CONF_EV_CHARGE_RATE_KW: 7,
            CONF_GRID_IMPORT_LIMIT_KW: 10,
            "ev_price_limit_enabled": True,
            "ev_max_import_price": 0,
        },
        entry_id="ev-a",
    )
    executor.ev_allocation_deadline_callback = deadlines.append
    ctx = _context(now)
    until = now + timedelta(minutes=30)
    assert not asyncio.run(executor.async_manual_ev_charging(True, ctx, charge_now_until=until)).applied
    ctx.ev_connected = True
    ctx.ev_target_soc_percent = 80
    ctx.slots[0].baseline_load_forecast_kw = 20
    assert not asyncio.run(executor.async_manual_ev_charging(True, ctx, charge_now_until=until)).applied
    ctx.slots[0].baseline_load_forecast_kw = 1
    result = asyncio.run(executor.async_manual_ev_charging(True, ctx, charge_now_until=until))
    assert result.applied
    assert deadlines == [until]
    assert store.data["ownership"]["ev_smart_charging_state"]
    assert store.data["outcomes"][-1].desired_state["charge_now_until"] == until.isoformat()


def test_charge_now_expiring_during_confirmation_retains_uncertain_load(monkeypatch) -> None:
    """A failed compensating stop must retain durable charger recovery state."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass(
        {"binary_sensor.ev_connected": "on", "input_boolean.ev_charger": "off", "sensor.feedback": "SUSPENDED_EVSE"}
    )
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    original_call = hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        if service == "turn_off":
            raise RuntimeError("stop rejected")
        await original_call(domain, service, data, blocking)
        clock[0] = now + timedelta(seconds=2)
        hass.states.values["sensor.feedback"] = "CHARGING"

    hass.services.async_call = dispatch
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
            CONF_EV_CHARGING: "sensor.feedback",
        },
        options={CONF_EV_CHARGE_RATE_KW: 7, CONF_GRID_IMPORT_LIMIT_KW: 10, CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0},
        entry_id="ev-a",
    )
    deadlines = []
    executor.ev_allocation_deadline_callback = deadlines.append
    ctx = _context(now)
    ctx.ev_connected, ctx.ev_target_soc_percent = True, 80
    until = now + timedelta(seconds=1)

    result = asyncio.run(executor.async_manual_ev_charging(True, ctx, charge_now_until=until))

    assert result.reason == "ev_allocation_expired"
    assert not result.applied and result.command_sent
    assert result.safe_state_confirmed is False
    assert result.rollback_succeeded is False
    assert deadlines == [until]
    assert store.data["ownership"]["ev_smart_charging_state"][CONF_EV_CHARGER] == "off"
    reservation = hass.data["ha_energy_planner"]["ev_grid_reservations"]["ev-a"]
    assert reservation["load_kw"] == 7 and reservation["retain_when_unloaded"] is True
    assert store.data["ev_grid_reservation"]["active"] is True
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED


def test_charge_now_fallback_capacity_failure_is_audited_before_any_start() -> None:
    now = datetime.now(UTC)
    hass = FakeHass({"binary_sensor.ev_connected": "on", "input_boolean.ev_charger": "off"})
    executor = Executor(
        FakeStore(),
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
        },
        options={CONF_EV_CHARGE_RATE_KW: 7, CONF_GRID_IMPORT_LIMIT_KW: 10},
    )
    ctx = _context(now)
    ctx.ev_connected, ctx.ev_target_soc_percent = True, 80
    ctx.slots[0].baseline_load_forecast_upper_kw = 8
    ctx.ev_evidence = {"commanded_kw": 7, "load_fallback": {"fallback_applied": True}}
    result = asyncio.run(executor.async_manual_ev_charging(True, ctx, charge_now_until=now + timedelta(minutes=30)))
    assert result.reason == "ev_load_fallback_capacity_pause"
    assert not hass.services.calls


def test_interruption_notification_is_deduplicated_and_can_be_disabled() -> None:
    executor = Executor(FakeStore(), hass=FakeHass({}), options={CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED: False})
    asyncio.run(executor._async_notify_ev_interrupted("ev_input_health_safety_stop"))
    assert not executor.hass.services.calls
    executor.options[CONF_PLAN_FALLBACK_NOTIFICATIONS_ENABLED] = True
    asyncio.run(executor._async_notify_ev_interrupted("ev_input_health_safety_stop"))
    asyncio.run(executor._async_notify_ev_interrupted("ev_input_health_safety_stop"))
    assert len(executor.hass.services.calls) == 1


def _device_calls(hass: Any) -> list[Any]:
    return [call for call in hass.services.calls if call[0] != "persistent_notification"]


def test_charge_now_target_reached_stops_even_with_automatic_ev_control_disabled() -> None:
    from custom_components.ha_energy_planner.models import Override

    now = datetime.now(UTC)
    store = FakeStore()
    store.data["ownership"] = {"ev_smart_charging_state": {"switch.ev": "off"}}
    hass = FakeHass({"switch.ev": "on", "binary_sensor.ev_connected": "on"})
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "switch.ev",
        },
        options={
            **DEFAULT_OPTIONS,
            CONF_EV_CONTROL_ENABLED: False,
            "ev_price_limit_enabled": True,
            "ev_max_import_price": 0,
        },
    )
    context = _context(now)
    context.ev_connected = True
    context.ev_target_soc_percent = 80
    context.active_overrides = [Override("manual_ev_charging", "charge_now", now + timedelta(minutes=30), "charge_now")]
    plan = SimpleNamespace(plan_id="manual", created_at=now, interval_minutes=5, input_issues=[])
    assert executor._owned_ev_safety_stop(plan, context) is None  # Economic ceiling is explicitly overridden.
    context.current_ev_soc_percent = 80
    action = executor._owned_ev_safety_stop(plan, context)
    assert action is not None
    assert action.desired_state["charging_reason"] == "ev_charge_now_target_reached"
    assert not action.desired_state["charging_required_now"]

    executable = EnergyPlan(
        plan_id="manual",
        created_at=now,
        horizon_hours=12,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DISABLED,
        summary="manual target",
        confidence=1,
        estimated_daily_cost=None,
        actions=[],
        preview=[],
    )
    asyncio.run(executor.async_evaluate(executable, context))
    assert hass.states.values["switch.ev"] == "off"
    assert not any(call[:2] == ("persistent_notification", "create") for call in hass.services.calls)


@pytest.mark.parametrize("automatic", [False, True])
def test_interruption_alert_clears_on_confirmed_resume_and_alerts_on_recurrence(automatic):
    now = datetime.now(UTC)
    hass = FakeHass({"input_boolean.ev_charger": "off", "binary_sensor.ev_connected": "on"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "input_boolean.ev_charger",
        },
        options={**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False, "ev_control_enabled": True},
    )
    _arm_store(store, executor)
    ctx = _context(now)
    reason = "ev_input_health_safety_stop"
    asyncio.run(executor._async_notify_ev_interrupted(reason))
    if automatic:
        action = PlanAction(
            "resume",
            "resume",
            now,
            now + timedelta(minutes=5),
            ActionAsset.EV,
            ActionKind.EV_START,
            {"charging_required_now": True},
            [],
            [],
            0,
            1,
        )
        plan = EnergyPlan(
            plan_id="resume",
            created_at=now,
            horizon_hours=12,
            interval_minutes=5,
            status="current",
            health=InputHealth.HEALTHY,
            mode=PlannerMode.ACTIVE_HEALTHY,
            summary="resume",
            confidence=1,
            estimated_daily_cost=None,
            actions=[action],
            preview=[],
        )
        asyncio.run(executor.async_evaluate(plan, ctx))
    else:
        assert asyncio.run(executor.async_manual_ev_charging(True, ctx)).applied
    assert hass.states.values["input_boolean.ev_charger"] == "on"
    asyncio.run(executor._async_notify_ev_interrupted(reason))
    alerts = [
        call
        for call in hass.services.calls
        if call[0] == "persistent_notification" and call[2].get("notification_id") == "ha_energy_planner_ev_interrupted"
    ]
    assert [call[1] for call in alerts] == ["create", "dismiss", "create"]


@pytest.mark.parametrize("elapsed_minutes, expected", [(10, True), (29, True), (30, False)])
def test_fallback_notifications_share_thirty_minute_warmup(
    monkeypatch: Any,
    elapsed_minutes: int,
    expected: bool,
) -> None:
    from custom_components.ha_energy_planner import executor as executor_module

    now = datetime.now(UTC)
    executor = Executor(
        FakeStore(),
        hass=FakeHass(),
        notification_grace_until=now + executor_module.PLAN_FALLBACK_STARTUP_NOTIFICATION_GRACE,
    )
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now + timedelta(minutes=elapsed_minutes))
    assert executor._in_notification_grace_period() is expected


def test_missing_charger_switch_is_rejected_without_command_or_allowance():
    from custom_components.ha_energy_planner.action_limits import action_budget
    from custom_components.ha_energy_planner.models import to_jsonable

    hass = FakeHass({"sensor.ev_charging": "CHARGING"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev_charger",
            CONF_EV_CHARGING: "sensor.ev_charging",
        },
    )
    for _ in range(12):
        result = asyncio.run(executor.async_compensate_ev_auto_start(None))
        assert result.reason == "ev_control_unavailable"
        assert not result.command_sent
    assert hass.services.calls == []
    assert "command_rate_limits" not in store.data
    assert all(row.result == OutcomeResult.REJECTED for row in store.data["outcomes"])
    rows = [to_jsonable(row) for row in store.data["outcomes"]]
    assert action_budget(rows, {"max_daily_ev_actions": 10}, datetime.now(UTC), "ev")["remaining"] == 10


def test_retired_controls_are_ignored_and_switch_recovers_owned_charging(monkeypatch):
    from custom_components.ha_energy_planner.discovery import CapabilityDiscovery
    from custom_components.ha_energy_planner.entry_data import remove_retired_config_keys

    switch = "switch.renamed_charger"
    old = {
        CONF_EV_CHARGER: switch,
        CONF_EV_CHARGING: switch,
        CONF_EV_CHARGER_START: "button.iq_ev_charger_1234_start_charging",
        CONF_EV_CHARGER_STOP: "button.iq_ev_charger_1234_stop_charging",
    }
    hass = FakeHass({switch: "off"})
    assert CapabilityDiscovery(hass, old).inspect().ev.supported
    repaired = remove_retired_config_keys(old)
    assert CapabilityDiscovery(hass, repaired).inspect().ev.supported
    store = FakeStore()
    executor = Executor(store, hass=hass, entry_data=repaired)
    assert asyncio.run(executor.async_manual_ev_charging(True, _context(datetime.now(UTC)))).applied
    assert asyncio.run(executor.async_compensate_ev_auto_start(None)).applied
    assert [(domain, service, data) for domain, service, data in hass.services.calls if domain == "switch"] == [
        ("switch", "turn_on", {"entity_id": switch}),
        ("switch", "turn_off", {"entity_id": switch}),
    ]
    # Keep the old command identity and snapshot: restoration safely stops the
    # verified charger rather than trying to replay the retired start button.
    hass.states.values[switch] = "on"
    store.data["ownership"] = {
        "ev_smart_charging_control_topology": repaired,
        "ev_smart_charging_command_entity_id": old[CONF_EV_CHARGER_START],
        "ev_smart_charging_state": {CONF_EV_CHARGER: "off", CONF_EV_CHARGER_START: None},
    }
    result = asyncio.run(executor.async_restore_device_control("ev", "test_upgrade"))
    assert result.result == OutcomeResult.RESTORED
    assert hass.states.values[switch] == "off"
    assert hass.services.calls[-2][0:2] == ("switch", "turn_off")
    assert not store.data["ownership"]


def test_empty_owned_topology_never_stops_a_replacement_charger() -> None:
    hass = FakeHass({"switch.replacement": "on"})
    store = FakeStore()
    ownership = {
        "ev_smart_charging_control_topology": {},
        "ev_smart_charging_command_entity_id": "button.retired_start",
        "ev_smart_charging_state": {"ev_charger_start_entity": None},
    }
    store.data["ownership"] = ownership
    executor = Executor(store, hass=hass, entry_data={CONF_EV_CHARGER: "switch.replacement"})
    outcome = asyncio.run(executor.async_restore_device_control("ev", "upgrade"))
    assert outcome.result == OutcomeResult.FAILED
    assert store.data["ownership"] == ownership
    assert hass.states.values["switch.replacement"] == "on"
    assert not any(call[2].get("entity_id") == "switch.replacement" for call in hass.services.calls)


def test_unknown_asset_has_no_service_target() -> None:
    assert _service_target_for_action(SimpleNamespace(asset="unknown"), {CONF_EV_CHARGER: "switch.charger"}) is None


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("failure", ["power_limit", "confirmation_retry"])
def test_ev_dispatched_target_loss_counts_toward_allowance_after_reload(monkeypatch, manual, failure) -> None:
    from copy import deepcopy
    from unittest.mock import AsyncMock

    from homeassistant.core import State

    from custom_components.ha_energy_planner import storage as storage_module
    from custom_components.ha_energy_planner.action_limits import action_budget
    from custom_components.ha_energy_planner.storage import PlannerStore

    backend = SimpleNamespace(async_save=AsyncMock(), async_load=AsyncMock())
    monkeypatch.setattr(storage_module, "Store", lambda *args, **kwargs: backend)
    now = datetime.now(UTC)
    hass = FakeHass()
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda _: [SimpleNamespace(entry_id="ev-a", runtime_data=object())]
    )
    hass.states.values = {
        "switch.charger": State("switch.charger", "off"),
        "binary_sensor.connected": State("binary_sensor.connected", "on"),
        "binary_sensor.charging": State("binary_sensor.charging", "off"),
        "number.limit": State("number.limit", "3", {"unit_of_measurement": "kW", "min": 1, "max": 7, "step": 1}),
        "sensor.power": State("sensor.power", "0", {"unit_of_measurement": "kW"}),
    }
    hass.states.get = hass.states.values.get

    async def lose_charger(domain, service, data, blocking=False):
        hass.services.calls.append((domain, service, data))
        if domain == "number":
            original = hass.states.values[data["entity_id"]]
            hass.states.values[data["entity_id"]] = State(
                data["entity_id"], str(data["value"]), dict(original.attributes)
            )
        hass.states.values["switch.charger"] = State("switch.charger", "unavailable")

    hass.services.async_call = lose_charger
    data = {
        CONF_EV_CHARGER: "switch.charger",
        CONF_EV_CONNECTED: "binary_sensor.connected",
        CONF_EV_CHARGING: "binary_sensor.charging",
    }
    limit = {"entity_id": "number.limit", "value": 7, "unit": "kW", "physical_power_kw": 7}
    if failure == "power_limit":
        data.update({"ev_power_limit_entity": "number.limit", "ev_power_entity": "sensor.power"})
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_EV_CHARGE_RATE_KW: 7,
        CONF_GRID_IMPORT_LIMIT_KW: 10,
        CONF_MAX_DAILY_EV_ACTIONS: 1,
        CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
        CONF_EV_CONFIRMATION_RETRIES: 1,
        "ev_limit_min": 1,
        "ev_limit_max": 7,
    }
    store = PlannerStore(hass, "ev-a")
    executor = Executor(store, hass=hass, entry_data=data, options=options, entry_id="ev-a")
    context = _context(now)
    if manual:
        result = asyncio.run(executor.async_manual_ev_charging(True, context))
        assert result.reason == "ev_control_unavailable" and result.command_sent
    else:
        _arm_store(store, executor)
        action = PlanAction(
            "loss",
            "plan-1",
            now,
            now + timedelta(minutes=5),
            ActionAsset.EV,
            ActionKind.EV_START,
            {"charging_required_now": True, **({"power_limit": limit} if failure == "power_limit" else {})},
            [],
            [],
            0,
            1,
        )
        plan = EnergyPlan(
            "plan-1",
            now,
            12,
            5,
            "current",
            InputHealth.HEALTHY,
            PlannerMode.ACTIVE_HEALTHY,
            "loss",
            1,
            None,
            actions=[action],
            preview=[],
        )
        asyncio.run(executor.async_evaluate(plan, context))
    assert len(hass.services.calls) == 1
    expected_service = ("number", "set_value") if failure == "power_limit" else ("switch", "turn_on")
    assert hass.services.calls[0][:2] == expected_service
    assert store.data["execution_audit"][-1]["reason"] == "ev_control_unavailable"
    assert store.data["execution_audit"][-1]["result"] == "failed"
    assert action_budget(store.data["action_attempts"], options, datetime.now(UTC), "ev")["used"] == 1
    assert store.data["action_attempts"][0]["command_sent"] is True
    backend.async_load.return_value = deepcopy(store.data)
    restored = PlannerStore(hass, "ev-a")
    asyncio.run(restored.async_load())
    assert action_budget(restored.data["action_attempts"], options, datetime.now(UTC), "ev")["remaining"] == 0
    assert restored.data["execution_audit"][-1]["command_sent"] is True


@pytest.mark.parametrize("legacy_control", [None, {}])
def test_cancelled_climate_transaction_retires_earlier_feedback(legacy_control):
    """Cancellation must not leave old target expectations authorizing later changes."""
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": legacy_control}
    executor = Executor(store)
    executor.hvac_feedback_commands = [{"deadline": datetime.now(UTC) + timedelta(minutes=1)}]
    adapter = DaikinHVACAdapter(SimpleNamespace(states=SimpleNamespace(get=lambda entity: None)), {})
    executor._configure_pending_hvac_adapter(adapter, {})
    adapter._command_callback(
        {"stage": "service_failed", "context_id": "cancelled", "failure_category": "CancelledError"}
    )
    assert executor.hvac_feedback_commands == []


@pytest.mark.parametrize("zone", [False, True])
def test_manual_supersession_retires_feedback_even_without_an_inflight_transaction(zone):
    executor = Executor.__new__(Executor)
    executor.pending_hvac_desired_state = None
    executor.hvac_feedback_commands = [{"context_id": "completed-command"}]
    if zone:
        assert executor.mark_pending_hvac_zone_manual_override("climate.zone") is False
    else:
        assert executor.mark_pending_hvac_manual_override() is False
    assert executor.hvac_feedback_commands == []


@pytest.mark.parametrize("age", [0, 180, 181, -1])
def test_hvac_confirmation_deadline_survives_executor_reload(monkeypatch, age):
    now = datetime(2026, 10, 17, tzinfo=UTC)
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now)
    store = FakeStore()
    issued = now - timedelta(seconds=age)
    record = {
        "entity_id": "climate.daikin",
        "context_id": "issued-once",
        "service": "set_hvac_mode",
        "requested": {"hvac_mode": "cool"},
        "issued_at": issued.isoformat(),
        "deadline": (issued + timedelta(seconds=180)).isoformat(),
    }
    original = {"hvac_mode": "off", "target_temperature": 19}
    store.data["ownership"] = {"hvac_control": {"main_state": original, "zone_states": {"climate.zone": 20}}}
    executor = Executor(store)
    asyncio.run(executor._async_persist_hvac_confirmation(record))
    assert store.data["ownership"]["hvac_control"]["main_state"] == original
    restarted = Executor(store)
    assert bool(restarted.hvac_feedback_commands) is (0 <= age < 180)
    if 0 <= age < 180:
        assert restarted.hvac_feedback_commands[0]["deadline"] == issued + timedelta(seconds=180)
    asyncio.run(restarted._async_persist_hvac_confirmation(None))
    assert "command_confirmation" not in store.data["ownership"]["hvac_control"]
    assert store.data["ownership"]["hvac_control"]["main_state"] == original


def test_invalid_legacy_confirmation_does_not_create_feedback_authority():
    store = FakeStore()
    store.data["ownership"] = {"hvac_control": {"command_confirmation": {"issued_at": "invalid"}}}
    assert not Executor(store).hvac_feedback_commands


@pytest.mark.parametrize("main", [False, True])
def test_manual_supersession_atomically_retires_pending_command_and_baseline(main):
    store = FakeStore()
    entity = "climate.daikin" if main else "climate.zone"
    store.data["ownership"] = {
        "hvac_control": {
            "main_state": {"hvac_mode": "off"},
            "zone_states": {"climate.zone": {"target_temperature": 20}},
            "command_confirmation": {"entity_id": entity},
        }
    }
    executor = Executor(store, entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"})
    asyncio.run(executor.async_persist_hvac_manual_supersessions(main, set() if main else {entity}))
    control = store.data["ownership"]["hvac_control"]
    assert "command_confirmation" not in control
    assert ("main_state" in control) is not main
    assert bool(control["zone_states"]) is main


def test_only_matching_pending_command_gets_extended_reconciliation():
    store = FakeStore()
    executor = Executor(store)
    adapter = DaikinHVACAdapter(SimpleNamespace(states=SimpleNamespace(get=lambda entity: None)), {})
    executor._configure_pending_hvac_adapter(adapter, {})
    for context, entity in (("mode", "climate.daikin"), ("zone", "climate.zone")):
        adapter._command_callback(
            {
                "stage": "issued",
                "context_id": context,
                "entity_id": entity,
                "domain": "climate",
                "service": "set_hvac_mode",
                "requested": {"hvac_mode": "cool"},
            }
        )
    deadlines = [item["deadline"] for item in executor.hvac_feedback_commands]
    adapter._command_callback({"stage": "readback_pending", "context_id": "mode"})
    assert executor.hvac_feedback_commands[0]["reconciling"] is True
    assert not executor.hvac_feedback_commands[1].get("reconciling")
    assert [item["deadline"] for item in executor.hvac_feedback_commands] == deadlines


@pytest.mark.parametrize(
    "save_boundary",
    [
        "before_replacement",
        "after_replacement",
        "manual_head",
        "manual_zone_during_retirement",
        "same_transaction",
        "before_replacement_takeover",
        "after_replacement_takeover",
    ],
)
def test_unsent_cool_confirmation_preserves_earlier_uncertainty(save_boundary: str) -> None:
    head, zone = "climate.daikin", "climate.bedroom"
    hass = FakeHass({head: "cool", zone: "cool"})
    prior = {
        "context_id": "earlier-command",
        "entity_id": zone if save_boundary == "manual_zone_during_retirement" else head,
        "service": "set_temperature",
        "requested": {"temperature": 21},
        "deadline": (datetime.now(UTC) + timedelta(minutes=2)).isoformat(),
    }
    pending = {"hvac_mode": "cool"}

    class StoreWithFailedReplacement(FakeStore):
        failed = False
        superseded_zone = False

        async def async_save_ownership(self, ownership: dict[str, Any]) -> None:
            confirmation = ownership.get("hvac_control", {}).get("command_confirmation")
            if confirmation and confirmation["context_id"] != prior["context_id"] and not self.failed:
                self.failed = True
                if save_boundary == "manual_head":
                    executor.mark_pending_hvac_manual_override()
                if not save_boundary.startswith("before_replacement"):
                    await super().async_save_ownership(ownership)
                raise OSError("replacement intent could not be saved")
            await super().async_save_ownership(ownership)
            if (
                self.failed
                and confirmation
                and save_boundary == "manual_zone_during_retirement"
                and not self.superseded_zone
            ):
                self.superseded_zone = executor.mark_pending_hvac_zone_manual_override(zone)

    store = StoreWithFailedReplacement()
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]}
    executor = Executor(store, hass=hass, entry_data=entry_data, options={CONF_CLIMATE_CONTROL_ENABLED: True})
    executor.pending_hvac_desired_state = pending
    adapter = DaikinHVACAdapter(hass, entry_data)
    if save_boundary != "same_transaction":
        store.data["ownership"] = {"hvac_control": {"command_confirmation": prior}}
    executor._configure_pending_hvac_adapter(adapter, pending)

    async def run() -> None:
        if save_boundary == "same_transaction":
            await adapter._async_save_confirmation(prior)
            pending["hvac_mode"] = "heat"
        previous = dict(store.data["ownership"]["hvac_control"]["command_confirmation"])
        if save_boundary.endswith("takeover"):
            _arm_store(store, executor)
            now = datetime.now(UTC)
            action = PlanAction(
                "cool",
                "plan-1",
                now - timedelta(minutes=1),
                now + timedelta(minutes=1),
                ActionAsset.DAIKIN,
                ActionKind.SET_HVAC,
                {"hvac_mode": "cool", "target_temperature": 19},
                [],
                [],
                None,
                1.0,
            )
            plan = EnergyPlan(
                "plan-1",
                now,
                24,
                5,
                "current",
                InputHealth.HEALTHY,
                PlannerMode.ACTIVE_HEALTHY,
                "test",
                1.0,
                None,
                [action],
                [],
            )
            await executor.async_evaluate(plan)
            refusal = store.data["outcomes"][-1]
            assert refusal.result == OutcomeResult.FAILED
            assert refusal.reason == "hvac_control_service_failed"
        else:
            with pytest.raises(OSError, match="replacement intent could not be saved"):
                await adapter._async_command(
                    hass,
                    "climate",
                    "set_temperature",
                    {"entity_id": head, "temperature": 19},
                )

        expected = None if save_boundary.startswith("manual") else previous
        assert store.data["ownership"]["hvac_control"].get("command_confirmation") == expected
        if not save_boundary.endswith("takeover"):
            assert adapter._recovery_confirmation == expected

    asyncio.run(run())
    assert hass.services.calls == []


def test_local_climate_refusal_preserves_previous_dispatched_feedback():
    from copy import deepcopy

    from custom_components.ha_energy_planner.adapter_helpers import DeviceTargetUnavailable

    head = "climate.daikin"
    hass = FakeHass({head: FakeState("unavailable")})
    executor = Executor(FakeStore(), hass=hass, entry_data={CONF_DAIKIN_CLIMATE: head})
    adapter = DaikinHVACAdapter(hass, executor.entry_data)
    executor._configure_pending_hvac_adapter(adapter, {})
    adapter._command_callback(
        {
            "stage": "issued",
            "context_id": "earlier-mode",
            "entity_id": head,
            "domain": "climate",
            "service": "set_hvac_mode",
            "requested": {"hvac_mode": "cool"},
        }
    )
    earlier_feedback = deepcopy(executor.hvac_feedback_commands)

    with pytest.raises(DeviceTargetUnavailable):
        asyncio.run(adapter._async_command(hass, "climate", "set_hvac_mode", {"entity_id": head, "hvac_mode": "heat"}))

    assert hass.services.calls == []
    assert executor.hvac_feedback_commands == earlier_feedback


def test_late_hvac_confirmation_starts_a_fresh_control_lease():
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    issued = datetime(2026, 10, 17, tzinfo=UTC)
    confirmed = issued + timedelta(seconds=150)
    transaction = HVACOwnershipTransaction({}, issued)
    provisional = transaction.prepare({"hvac_mode": "cool"}, {}, {}, {"hvac_mode": "off"})
    result = transaction.complete(
        HVACCommandResult(True, "hvac_action_applied", {}, {}, {}),
        provisional,
        {"hvac_mode": "cool"},
        main_state_superseded=False,
        superseded_zone_entity_ids=set(),
        confirmed_at=confirmed,
    )
    assert result["planner_hvac_action_expires_at"] == confirmed + timedelta(minutes=2)
    assert result["hvac_control"]["main_state"] == {"hvac_mode": "off"}


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("latest", [None, {"entity_id": "climate.daikin", "context_id": "latest"}])
def test_review_failed_acquisition_uses_current_command_uncertainty(rollback, latest):
    from copy import deepcopy

    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    original = {"hvac_mode": "off", "target_temperature": 19}
    previous = {"hvac_control": {"main_state": original, "command_confirmation": {"context_id": "old"}}}
    current = deepcopy(previous)
    current["hvac_control"].pop("command_confirmation")
    if latest is not None:
        current["hvac_control"]["command_confirmation"] = latest
    result = HVACOwnershipTransaction(previous, datetime.now(UTC)).complete(
        HVACCommandResult(False, "failed", {}, {}, {}, rollback, saved_main_state=original),
        current,
        {},
        main_state_superseded=False,
        superseded_zone_entity_ids=set(),
    )
    assert result["hvac_control"].get("command_confirmation") == latest
    assert result["hvac_control"]["main_state"] == original


@pytest.mark.parametrize("path", ["release", "safe_state"])
@pytest.mark.parametrize("error", [False, True])
@pytest.mark.parametrize("latest", [None, {"entity_id": "climate.daikin", "context_id": "latest"}])
def test_review_failed_release_uses_current_command_uncertainty(monkeypatch, path, error, latest):
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult

    store = FakeStore()
    original = {"hvac_mode": "off", "target_temperature": 19}
    store.data["ownership"] = {
        "hvac_control": {
            "main_state": original,
            "command_confirmation": {"context_id": "old"},
        }
    }
    executor = Executor(store, hass=FakeHass(), entry_data={CONF_DAIKIN_CLIMATE: "climate.daikin"})

    class Adapter(_HVACAdapterDouble):
        def __init__(self, *args):
            pass

        async def async_restore(self, *args):
            await executor._async_persist_hvac_confirmation(latest, restoration=True)
            if error:
                raise RuntimeError("restore failed after updating intent")
            return HVACCommandResult(False, "hvac_release_failed", {}, {}, {}, False, saved_main_state=original)

    monkeypatch.setattr(executor_module, "DaikinHVACAdapter", Adapter)
    if path == "release":
        result = asyncio.run(executor.async_release_hvac_control("retry"))
    else:
        result = asyncio.run(executor.async_restore_device_control("daikin", "retry"))
    assert result.result == OutcomeResult.FAILED
    assert store.data["ownership"]["hvac_control"].get("command_confirmation") == latest
    assert store.data["ownership"]["hvac_control"]["main_state"] == original


@pytest.mark.parametrize(
    "history",
    [None, [None], [{"issued_at": "invalid"}], [{"issued_at": "2026-10-17T00:00:00+00:00", "confirmed_at": "bad"}]],
)
def test_review_invalid_activation_history_grants_no_proof(history):
    assert executor_module._restored_hvac_mode_commands(history) == []


def test_review_rehydrated_activation_history_is_bounded_and_keeps_unconfirmed_retirements():
    now = datetime.now(UTC)
    history = [
        {
            "issued_at": now.isoformat(),
            "context_id": str(index),
            **({"confirmed_at": now.isoformat()} if index != 32 else {}),
        }
        for index in range(33)
    ]
    result = executor_module._restored_hvac_mode_commands(history)
    assert len(result) == 30
    assert result[0]["context_id"] == "3"
    assert result[0]["issued_at"] == result[0]["confirmed_at"] == now
    assert "confirmed_at" not in result[-1]
    assert isinstance(history[3]["issued_at"], str)


def test_review_confirmation_copy_supports_aliases_and_legacy_control():
    from custom_components.ha_energy_planner.hvac_control import copy_pending_confirmation

    control = {"command_confirmation": {"context_id": "pending"}}
    copy_pending_confirmation(control, control)
    assert control["command_confirmation"]["context_id"] == "pending"
    copy_pending_confirmation(control, None)
    assert "command_confirmation" not in control


@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("safe", [False, True])
def test_vehicle_refusal_execution_retains_uncertainty_and_counts_real_attempts(monkeypatch, manual, safe):
    from custom_components.ha_energy_planner.action_limits import counted_attempt
    from custom_components.ha_energy_planner.ev_adapter import EVCommandResult
    from custom_components.ha_energy_planner.models import to_jsonable

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    context.current_ev_soc_percent = 79
    context.ev_target_soc_percent = 80
    hass = FakeHass({"switch.ev": "off", "sensor.status": "SUSPENDED_EVSE"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev", runtime_data=object())]
    )
    store = FakeStore()
    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        CONF_EV_CONTROL_ENABLED: True,
        CONF_EV_CHARGE_RATE_KW: 6,
        CONF_GRID_IMPORT_LIMIT_KW: 20,
    }
    executor = Executor(
        store,
        hass=hass,
        options=options,
        entry_id="ev",
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
    )
    _arm_store(store, executor)
    store.data["ev_telemetry"] = {
        "version": 1,
        "command_exposure": {"at": (now - timedelta(minutes=1)).isoformat(), "cost_per_hour": 1},
    }
    deadlines = []
    executor.ev_allocation_deadline_callback = deadlines.append
    result = EVCommandResult(
        False,
        "ev_vehicle_suspended",
        {CONF_EV_CHARGER: "off"},
        {CONF_EV_CHARGER: "off" if safe else "on"},
        command_sent=True,
        rollback_succeeded=safe,
        safe_state_confirmed=safe,
    )

    class RefusingAdapter:
        def __init__(self, *args, **kwargs):
            pass

        async def async_execute(self, action):
            return result

        async def async_set_charging(self, enabled):
            return result

    monkeypatch.setattr(executor_module, "EVChargerAdapter", RefusingAdapter)
    action = PlanAction(
        "ev",
        "plan",
        now - timedelta(seconds=1),
        now + timedelta(minutes=5),
        ActionAsset.EV,
        ActionKind.EV_START,
        {"charging_required_now": True},
        [],
        [],
        None,
        1,
    )
    plan = EnergyPlan(
        "plan", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1, None, [action], []
    )
    if manual:
        asyncio.run(executor.async_manual_ev_charging(True, context))
    else:
        asyncio.run(executor.async_evaluate(plan, context))
    assert store.data["ev_telemetry"]["vehicle_suspended"]
    assert bool(store.data.get("control_pause")) is not safe
    assert bool(hass.data["ha_energy_planner"]["ev_grid_reservations"]) is not safe
    assert bool(store.data["ownership"]) is not safe
    assert bool(store.data["ev_telemetry"].get("command_exposure")) is not safe
    assert store.data["ev_telemetry"].get("emergency_spend", 0) > 0
    assert deadlines[-1] is None
    outcome = store.data["outcomes"][-1]
    assert outcome.result == (OutcomeResult.SKIPPED if safe else OutcomeResult.FAILED)
    assert counted_attempt(to_jsonable(outcome))
    assert not any(call[0] == "persistent_notification" and call[1] == "create" for call in hass.services.calls)


@pytest.mark.parametrize("permission", ["on", "off"])
def test_fresh_refusal_stops_stale_plan_and_persists_across_evse_feedback(permission):
    from custom_components.ha_energy_planner.action_limits import counted_attempt
    from custom_components.ha_energy_planner.models import to_jsonable

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    context.current_ev_soc_percent = 79
    context.ev_target_soc_percent = 80
    hass = FakeHass({"switch.ev": permission, "sensor.status": "SUSPENDED_EV"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False, CONF_EV_CONTROL_ENABLED: True},
    )
    _arm_store(store, executor)
    action = PlanAction(
        "ev",
        "plan",
        now - timedelta(seconds=1),
        now + timedelta(minutes=5),
        ActionAsset.EV,
        ActionKind.EV_START,
        {"charging_required_now": True, "power_limit": {"value": 3}},
        [],
        [],
        None,
        1,
    )
    plan = EnergyPlan(
        "plan", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1, None, [action], []
    )
    asyncio.run(executor.async_evaluate(plan, context))
    assert hass.states.values["switch.ev"] == "off"
    assert store.data["ev_telemetry"]["vehicle_suspended"]
    assert not store.data.get("control_pause")
    assert all(call[1] == "turn_off" for call in hass.services.calls if call[0] == "switch")
    assert not any(call[0] == "persistent_notification" and call[1] == "create" for call in hass.services.calls)
    first_count = sum(call[0] == "switch" for call in hass.services.calls)
    hass.states.values["sensor.status"] = "SUSPENDED_EVSE"
    asyncio.run(executor.async_evaluate(plan, context))
    assert sum(call[0] == "switch" for call in hass.services.calls) == first_count
    assert store.data["outcomes"][-1].result == OutcomeResult.SKIPPED
    assert not counted_attempt(to_jsonable(store.data["outcomes"][-1]))


def test_explicit_manual_start_resets_latch_once_but_live_refusal_still_blocks():
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    hass = FakeHass({"switch.ev": "off", "sensor.status": "SUSPENDED_EV"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={CONF_EV_CHARGE_RATE_KW: 6, CONF_GRID_IMPORT_LIMIT_KW: 20, CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0},
    )
    store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {"identity": suspension_identity(executor.entry_data)},
    }
    result = asyncio.run(executor.async_manual_ev_charging(True, context))
    assert result.reason == "ev_vehicle_suspended" and not result.command_sent
    assert not hass.services.calls
    assert not store.data.get("control_pause")
    hass.states.values["sensor.status"] = "off"
    original = hass.services.async_call

    async def confirm(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if service == "turn_on":
            hass.states.values["sensor.status"] = FakeState(
                "charging", {"sampled_at_utc": datetime.now(UTC).isoformat()}
            )

    hass.services.async_call = confirm
    assert asyncio.run(executor.async_manual_ev_charging(True, context)).applied
    assert not store.data["ev_telemetry"]["vehicle_suspended"]


def test_executor_refusal_guard_without_context_uses_persisted_scope():
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    hass = FakeHass({"sensor.status": "SUSPENDED_EVSE"})
    store = FakeStore()
    executor = Executor(store, hass=hass, entry_data={CONF_EV_CHARGING: "sensor.status"})
    store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {"identity": suspension_identity(executor.entry_data)},
    }
    assert asyncio.run(executor._async_ev_vehicle_suspension(None))
    assert not asyncio.run(Executor(FakeStore())._async_ev_vehicle_suspension(None))


@pytest.mark.parametrize("failure", ["capacity", "lease", "confirmation"])
def test_rejected_or_unconfirmed_manual_attempt_preserves_refusal(failure):
    from copy import deepcopy

    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    context.current_ev_soc_percent = 79
    context.ev_target_soc_percent = 80
    hass = FakeHass({"switch.ev": "off", "sensor.status": "SUSPENDED_EVSE"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_id="ev",
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={
            CONF_EV_CHARGE_RATE_KW: 6,
            CONF_GRID_IMPORT_LIMIT_KW: 1 if failure == "capacity" else 20,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
            CONF_EV_CONFIRMATION_RETRIES: 0,
        },
    )
    store.data["ev_telemetry"] = {
        "version": 1,
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(executor.entry_data),
            "at": (now - timedelta(hours=1)).isoformat(),
            "target_soc": 80,
            "feedback": "SuspendedEV",
            "source": "charging_feedback",
        },
    }
    prior = deepcopy(store.data["ev_telemetry"]["vehicle_refusal"])
    until = (now + timedelta(minutes=30)) if failure == "lease" else None
    result = asyncio.run(executor.async_manual_ev_charging(True, context, charge_now_until=until))
    assert not result.applied
    assert store.data["ev_telemetry"]["vehicle_suspended"]
    assert store.data["ev_telemetry"]["vehicle_refusal"] == prior
    if failure != "confirmation":
        assert not any(call[0] == "switch" for call in hass.services.calls)


def test_blocked_manual_attempt_does_not_fabricate_a_fresh_vehicle_refusal():
    from copy import deepcopy

    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    now = datetime.now(UTC)
    hass = FakeHass({"switch.ev": "off", "sensor.status": "faulted"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={CONF_EV_CHARGE_RATE_KW: 6, CONF_GRID_IMPORT_LIMIT_KW: 20},
    )
    store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(executor.entry_data),
            "at": (now - timedelta(hours=1)).isoformat(),
            "target_soc": 80,
            "feedback": "SuspendedEV",
            "source": "charging_feedback",
        },
    }
    prior = deepcopy(store.data["ev_telemetry"]["vehicle_refusal"])
    result = asyncio.run(executor.async_manual_ev_charging(True, _context(now)))
    assert not result.applied and not result.command_sent
    assert store.data["ev_telemetry"]["vehicle_refusal"] == prior


@pytest.mark.parametrize("manual", [False, True])
def test_power_failure_refusal_metadata_is_persisted_without_hiding_the_failure(monkeypatch, manual):
    from custom_components.ha_energy_planner.ev_adapter import EVCommandResult

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    context.ev_target_soc_percent = 80
    hass = FakeHass({"switch.ev": "off", "sensor.status": "SUSPENDED_EVSE"})
    hass.data = {}
    hass.config_entries = SimpleNamespace(
        async_entries=lambda domain: [SimpleNamespace(entry_id="ev", runtime_data=object())]
    )
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_id="ev",
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_EV_CHARGE_RATE_KW: 6,
            CONF_GRID_IMPORT_LIMIT_KW: 20,
        },
    )
    _arm_store(store, executor)

    class FailedAdapter:
        def __init__(self, *args, **kwargs):
            pass

        async def async_set_charging(self, enabled):
            return EVCommandResult(
                False,
                "ev_power_limit_unconfirmed",
                {CONF_EV_CHARGER: "off"},
                {
                    CONF_EV_CHARGER: "off",
                    "vehicle_refusal_feedback": "SuspendedEV",
                    "vehicle_refusal_at": now.isoformat(),
                },
                command_sent=True,
                safe_state_confirmed=True,
            )

        async def async_execute(self, action):
            return await self.async_set_charging(True)

    monkeypatch.setattr(executor_module, "EVChargerAdapter", FailedAdapter)
    if manual:
        asyncio.run(executor.async_manual_ev_charging(True, context))
    else:
        action = PlanAction(
            "ev",
            "plan",
            now - timedelta(seconds=1),
            now + timedelta(minutes=5),
            ActionAsset.EV,
            ActionKind.EV_START,
            {},
            [],
            [],
            None,
            1,
        )
        plan = EnergyPlan(
            "plan",
            now,
            24,
            5,
            "current",
            InputHealth.HEALTHY,
            PlannerMode.ACTIVE_HEALTHY,
            "test",
            1,
            None,
            [action],
            [],
        )
        asyncio.run(executor.async_evaluate(plan, context))
    assert store.data["ev_telemetry"]["vehicle_suspended"]
    assert store.data["ev_telemetry"]["vehicle_refusal"]["feedback"] == "SuspendedEV"
    assert store.data["control_pause"]["reason"] == "ev_power_limit_unconfirmed"
    assert store.data["outcomes"][-1].result == OutcomeResult.FAILED
    assert store.data["ev_grid_reservation"]["active"]
    assert store.data["ownership"]


def test_no_command_refusal_preflight_retains_original_unplug_evidence():
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity, vehicle_suspension_evidence

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_target_soc_percent = 80
    hass = FakeHass({"sensor.status": "SUSPENDED_EV"})
    store = FakeStore()
    executor = Executor(store, hass=hass, entry_data={CONF_EV_CHARGING: "sensor.status"})
    first_at = (now - timedelta(minutes=5)).isoformat()
    disconnected_at = (now - timedelta(minutes=4)).isoformat()
    store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(executor.entry_data),
            "at": first_at,
            "disconnected_at": disconnected_at,
            "target_soc": 80,
        },
    }
    asyncio.run(executor._async_remember_ev_refusal(context))
    record = store.data["ev_telemetry"]
    assert record["vehicle_refusal"]["at"] == first_at
    assert record["vehicle_refusal"]["disconnected_at"] == disconnected_at
    replugged = {
        "suspension_identity": suspension_identity(executor.entry_data),
        "connected": True,
        "connected_reported_at": now.isoformat(),
        "target_soc": 80,
    }
    assert not vehicle_suspension_evidence(record, replugged)["vehicle_suspended"]


@pytest.mark.parametrize("kind", [ActionKind.EV_STOP, ActionKind.EV_START])
def test_refusal_storage_failure_cannot_block_safe_stop(kind):
    class FailingTelemetryStore(FakeStore):
        async def async_save_ev_telemetry(self, record):
            raise OSError("telemetry storage unavailable")

    now = datetime.now(UTC)
    hass = FakeHass({"switch.ev": "on", "sensor.status": "SUSPENDED_EV"})
    store = FailingTelemetryStore()
    store.data["ownership"] = {"ev_smart_charging_state": {CONF_EV_CHARGER: "off"}}
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={
            **DEFAULT_OPTIONS,
            "planner_enabled": True,
            "dry_run": False,
            CONF_EV_CONTROL_ENABLED: True,
            CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0,
        },
    )
    _arm_store(store, executor)
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    action = PlanAction(
        "ev",
        "plan",
        now - timedelta(seconds=1),
        now + timedelta(minutes=5),
        ActionAsset.EV,
        kind,
        {"charging_required_now": kind == ActionKind.EV_START},
        [],
        [],
        None,
        1,
    )
    plan = EnergyPlan(
        "plan", now, 24, 5, "current", InputHealth.HEALTHY, PlannerMode.ACTIVE_HEALTHY, "test", 1, None, [action], []
    )
    asyncio.run(executor.async_evaluate(plan, context))
    assert hass.states.values["switch.ev"] == "off"
    assert store.data["ev_telemetry"]["vehicle_suspended"]
    assert not any(call[1] == "turn_on" for call in hass.services.calls)


def test_verified_policy_unplug_clears_refusal_without_a_disconnected_telemetry_sample():
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    now = datetime.now(UTC)
    hass = FakeHass({"switch.ev": "off", "sensor.status": "SUSPENDED_EVSE", "binary_sensor.plug": "off"})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={
            CONF_EV_CHARGER: "switch.ev",
            CONF_EV_CHARGING: "sensor.status",
            CONF_EV_CONNECTED: "binary_sensor.plug",
        },
    )
    store.data["ev_telemetry"] = {
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(executor.entry_data),
            "at": (now - timedelta(minutes=5)).isoformat(),
            "target_soc": 80,
        },
        "last_sample": {"connected": True},
    }
    asyncio.run(executor.async_release_ev_policy(unplugged=True))
    assert not store.data["ev_telemetry"]["vehicle_suspended"]
    hass.states.values["binary_sensor.plug"] = "on"
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    context.ev_target_soc_percent = 80
    assert not asyncio.run(executor._async_ev_vehicle_suspension(context))


def test_old_policy_release_preserves_refusal_received_during_its_write(monkeypatch):
    now = datetime.now(UTC)
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now)

    class RefusalDuringReleaseStore(FakeStore):
        async def async_save_ownership(self, ownership):
            self.data["ev_telemetry"] = {
                "vehicle_suspended": True,
                "vehicle_refusal": {"at": (now + timedelta(seconds=1)).isoformat(), "feedback": "SUSPENDED_EV"},
            }
            await super().async_save_ownership(ownership)

    store = RefusalDuringReleaseStore()
    executor = Executor(store, hass=FakeHass())
    asyncio.run(executor.async_release_ev_policy(unplugged=True))
    assert store.data["ev_telemetry"]["vehicle_suspended"]


@pytest.mark.parametrize("offset,cleared", [(-1, False), (None, False), (1, True)])
def test_manual_start_cannot_reset_newer_refusal_using_cached_charging(offset, cleared):
    from custom_components.ha_energy_planner.ev_telemetry import suspension_identity

    now = datetime.now(UTC)
    context = _context(now)
    context.ev_connected = True
    context.ev_target_soc_percent = 80
    refusal_at = now - timedelta(minutes=1)
    source_at = (refusal_at + timedelta(seconds=offset)).isoformat() if offset is not None else None
    hass = FakeHass({"switch.ev": "off", "sensor.status": FakeState("Charging", {"sampled_at_utc": source_at})})
    store = FakeStore()
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "sensor.status"},
        options={CONF_EV_CHARGE_RATE_KW: 6, CONF_GRID_IMPORT_LIMIT_KW: 20, CONF_EV_CONFIRMATION_TIMEOUT_SECONDS: 0},
    )
    store.data["ev_telemetry"] = {
        "version": 1,
        "vehicle_suspended": True,
        "vehicle_refusal": {
            "identity": suspension_identity(executor.entry_data),
            "at": refusal_at.isoformat(),
            "target_soc": 80,
        },
    }
    assert asyncio.run(executor.async_manual_ev_charging(True, context)).applied
    assert store.data["ev_telemetry"]["vehicle_suspended"] is not cleared


@pytest.mark.parametrize("record", [{"status": "unresolved"}, {"request": {"command_id": "pending"}}])
def test_discharge_fence_prevents_unowned_profile_fallback(record):
    store = FakeStore()
    store.data["battery_dispatch"] = record
    hass = FakeHass({"select.enphase": "Self Consumption"})
    executor = Executor(
        store,
        hass=hass,
        entry_data={CONF_ENPHASE_PROFILE: "select.enphase", CONF_ENPHASE_AI_PROFILE: "AI Optimisation"},
        options={CONF_ENPHASE_CONTROL_ENABLED: True},
    )
    asyncio.run(executor.async_restore_safe_state("manual"))
    assert hass.states.values["select.enphase"] == "Self Consumption"
    assert not any(call[0] == "select" for call in hass.services.calls)


def test_startup_meter_gap_after_confirmed_dispatch(ev_start_execution, monkeypatch):
    plan, store, hass, executor = ev_start_execution
    now = plan.created_at
    monkeypatch.setattr(executor_module.dt_util, "utcnow", lambda: now)
    deadlines = []
    executor.ev_meter_deadline_callback = deadlines.append
    context = _context(now)
    context.ev_connected = True
    context.ev_charging = False
    context.ev_evidence.update(power_limit_mapped=True, power_capability=object())
    asyncio.run(executor.async_evaluate(plan, context))
    assert hass.states.values["input_boolean.ev_start"] == "on"
    assert executor._ev_meter_start == now
    assert executor._owned_ev_safety_stop(plan, context) is None
    calls = list(hass.services.calls)
    context.ev_charging = True
    context.ev_evidence["power_capability"] = None
    context.input_issues = ["ev_power_feedback_unavailable"]
    now += timedelta(seconds=14)
    assert executor._owned_ev_safety_stop(plan, context) is None
    asyncio.run(executor.async_evaluate(plan, context))
    assert hass.services.calls == calls
    assert context.input_issues == ["ev_power_feedback_unavailable"]
    now = plan.created_at + timedelta(seconds=299)
    assert executor._owned_ev_safety_stop(plan, context) is None
    assert deadlines == [plan.created_at + timedelta(minutes=5)]
    now += timedelta(seconds=1)
    assert executor._owned_ev_safety_stop(plan, context) is not None
    asyncio.run(executor.async_restore_device_control("ev", "ev_power_feedback_unavailable"))
    assert ("input_boolean", "turn_off", {"entity_id": "input_boolean.ev_start"}) in hass.services.calls
    assert hass.states.values["input_boolean.ev_start"] == "off"


@pytest.mark.parametrize("fault", ["soc", "price", "confidence", "grid", "disconnect", "unsafe", "idle", "recovered"])
def test_startup_meter_only_defers_missing_power(ev_start_execution, fault):
    plan, store, _, executor = ev_start_execution
    context = _context(plan.created_at)
    context.ev_connected = context.ev_charging = True
    context.input_issues = ["ev_power_feedback_unavailable"]
    store.data["ownership"] = {"ev_smart_charging_state": {CONF_EV_CHARGER: "off"}}
    deadlines = []
    executor.ev_meter_deadline_callback = deadlines.append
    # No window after restart or adoption.
    assert executor._owned_ev_safety_stop(plan, context) is not None
    executor._ev_meter_start = plan.created_at
    if fault == "soc":
        context.input_issues.append("ev_soc_unavailable")
    elif fault == "price":
        executor.options["ev_price_limit_enabled"] = True
        context.slots.clear()
    elif fault == "confidence":
        context.forecast_confidence_by_source = {CONF_PV_FORECAST: 0.1}
    elif fault == "grid":
        plan.input_issues = ["grid_import_limit_exceeded"]
    elif fault == "disconnect":
        context.ev_connected = False
    elif fault == "unsafe":
        context.input_health = InputHealth.UNSAFE
    elif fault == "idle":
        context.ev_charging = False
    else:
        assert executor._owned_ev_safety_stop(plan, context) is None
        context.input_issues.clear()
        assert executor._owned_ev_safety_stop(plan, context) is None
        assert deadlines[-1] is None
        context.input_issues.append("ev_power_feedback_unavailable")
    assert executor._owned_ev_safety_stop(plan, context) is not None


def test_green_adjustment_rechecks_hold_after_waiting_for_command_lock() -> None:
    """A plan captured during 13 A startup cannot immediately restart at 11 A."""
    now = datetime.now(UTC)
    store = FakeStore()
    executor = Executor(store, options={CONF_EV_CONTROL_ENABLED: True})
    _arm_store(store, executor)
    action = SimpleNamespace(
        asset=ActionAsset.EV,
        kind=ActionKind.EV_SCHEDULE,
        desired_state={
            "vehicle_mode": "green_charge",
            "vehicle_key": "car",
            "green_adjustment": True,
            "charging_required_now": True,
            "power_limit": {"entity_id": "number.amps", "value": 11},
        },
    )
    assert executor._control_rejection_reason(action, now) is None
    store.data["ev_green_runtime"] = {
        "key": "car",
        "entity": "number.amps",
        "amps": 13,
        "until": (now + timedelta(minutes=30)).isoformat(),
    }
    assert executor._control_rejection_reason(action, now) == "green_holding"
    assert executor._control_rejection_reason(action, now + timedelta(minutes=30)) is None
    action.desired_state["charging_required_now"] = False
    assert executor._control_rejection_reason(action, now) is None
