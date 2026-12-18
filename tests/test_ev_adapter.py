"""Tests for EV Smart Charging adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.ha_energy_planner import ev_adapter as ev_adapter_module
from custom_components.ha_energy_planner.const import (
    CONF_EV_CHARGER,
    CONF_EV_CHARGING,
    CONF_EV_CONNECTED,
    CONF_EV_SMART_CHARGING_READY_BY,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
)
from custom_components.ha_energy_planner.ev_adapter import EVChargerAdapter
from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] | None = None
    entity_id: str | None = None


class FakeStates:
    """Minimal HA states registry."""

    def __init__(self, values: dict[str, str | FakeState]) -> None:
        self.values = values

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        if isinstance(value, FakeState):
            return value
        return FakeState(value)


class FakeServices:
    """Minimal HA service bus."""

    def __init__(self, states: FakeStates) -> None:
        self.states = states
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def async_call(self, domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        self.calls.append((domain, service, data))
        entity_id = data["entity_id"]
        if service in {"turn_on", "press"}:
            self.states.values[entity_id] = "on"
        elif service == "turn_off":
            self.states.values[entity_id] = "off"
        elif "option" in data:
            self.states.values[entity_id] = str(data["option"])
        elif "value" in data:
            self.states.values[entity_id] = str(data["value"])
        elif "time" in data:
            self.states.values[entity_id] = str(data["time"])

    def has_service(self, domain: str, service: str) -> bool:
        return True


class PreflightServices(FakeServices):
    """Service bus with selective service availability."""

    def has_service(self, domain: str, service: str) -> bool:
        return not (domain == "input_datetime" and service == "set_datetime")


class FailingServices(FakeServices):
    """Service bus that raises for helper writes."""

    async def async_call(self, domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        raise RuntimeError("service unavailable")


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, str | FakeState]) -> None:
        self.states = FakeStates(values)
        self.services = FakeServices(self.states)


class FailingHass(FakeHass):
    """HA object with failing services."""

    def __init__(self, values: dict[str, str]) -> None:
        self.states = FakeStates(values)
        self.services = FailingServices(self.states)


class PreflightHass(FakeHass):
    """HA object with a missing ready-by helper service."""

    def __init__(self, values: dict[str, str]) -> None:
        self.states = FakeStates(values)
        self.services = PreflightServices(self.states)


class ConfirmingServices(FakeServices):
    """Service bus that also updates charger feedback."""

    async def async_call(self, domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        await super().async_call(domain, service, data, blocking)
        if service in {"turn_on", "press"}:
            self.states.values["binary_sensor.ev_charging"] = "on"
        elif service == "turn_off":
            self.states.values["binary_sensor.ev_charging"] = "off"


class ConfirmingHass(FakeHass):
    """HA object whose charging feedback follows control calls."""

    def __init__(self, values: dict[str, str]) -> None:
        self.states = FakeStates(values)
        self.services = ConfirmingServices(self.states)


def _action(kind: ActionKind, desired_state: dict[str, Any] | None = None) -> PlanAction:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    return PlanAction(
        action_id=kind,
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=kind,
        desired_state=desired_state or {},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )


def test_ev_schedule_sets_helpers_then_starts() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "connected_not_charging",
            "switch.ev_start": "off",
            "switch.ev_stop": "on",
            "input_number.ev_target_soc": "50",
            "input_text.ev_ready_by": "06:00",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",

            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_text.ev_ready_by",
        },
    )
    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )
    assert result.applied is True
    assert hass.services.calls == [
        ("input_number", "set_value", {"entity_id": "input_number.ev_target_soc", "value": 80}),
        ("input_text", "set_value", {"entity_id": "input_text.ev_ready_by", "value": "07:00"}),
        ("switch", "turn_on", {"entity_id": "switch.ev_start"}),
    ]


def test_set_ready_by_updates_helper_without_starting_charging() -> None:
    hass = FakeHass({"input_datetime.ev_ready_by": "06:00:00", "switch.ev_start": "off"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ev_ready_by",
            CONF_EV_CHARGER: "switch.ev_start",
        },
    )

    result = asyncio.run(adapter.async_set_ready_by("23:45"))

    assert result.applied is True
    assert result.reason == "ev_ready_by_helper_updated"
    assert result.pre_state[CONF_EV_SMART_CHARGING_READY_BY] == "06:00:00"
    assert result.post_state[CONF_EV_SMART_CHARGING_READY_BY] == "23:45"
    assert hass.states.values["switch.ev_start"] == "off"
    assert hass.services.calls == [
        ("input_datetime", "set_datetime", {"entity_id": "input_datetime.ev_ready_by", "time": "23:45"})
    ]


def test_set_ready_by_reports_missing_helper() -> None:
    adapter = EVChargerAdapter(FakeHass({}), {})

    result = asyncio.run(adapter.async_set_ready_by("23:45"))

    assert result.applied is False
    assert result.reason == "ev_ready_by_helper_not_configured"


def test_set_ready_by_reports_unsupported_helper_domain() -> None:
    adapter = EVChargerAdapter(
        FakeHass({"sensor.ready_by": "06:00"}),
        {CONF_EV_SMART_CHARGING_READY_BY: "sensor.ready_by"},
    )

    result = asyncio.run(adapter.async_set_ready_by("23:45"))

    assert result.applied is False
    assert result.reason == "ev_ready_by_helper_unsupported"


def test_set_ready_by_reports_helper_service_failure() -> None:
    adapter = EVChargerAdapter(
        FailingHass({"input_datetime.ready_by": "06:00:00"}),
        {CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ready_by"},
    )

    result = asyncio.run(adapter.async_set_ready_by("23:45"))

    assert result.applied is False
    assert result.reason == "ev_ready_by_helper_unsupported"


def test_ev_schedule_skips_helper_writes_when_values_already_match() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "input_number.ev_target_soc": "80.0",
            "input_datetime.ev_ready_by": "07:00:00",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ev_ready_by",
        },
    )

    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )

    assert result.applied is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.ev_start"}),
    ]


def test_ev_schedule_sets_select_target_soc_and_ready_by_helpers() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "select.ev_target_soc": FakeState("70%", {"options": ["70%", "80%", "90%"]}),
            "input_select.ev_ready_by": FakeState("06:00", {"options": ["06:00", "07:00:00", "08:00"]}),
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "select.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_select.ev_ready_by",
        },
    )

    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )

    assert result.applied is True
    assert hass.services.calls == [
        ("select", "select_option", {"entity_id": "select.ev_target_soc", "option": "80%"}),
        ("input_select", "select_option", {"entity_id": "input_select.ev_ready_by", "option": "07:00:00"}),
        ("switch", "turn_on", {"entity_id": "switch.ev_start"}),
    ]


def test_ev_schedule_accepts_matching_read_only_target_soc_sensor() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "sensor.ev_target_soc": FakeState(
                "80",
                {
                    "state_class": "measurement",
                    "unit_of_measurement": "%",
                    "device_class": "battery",
                    "friendly_name": "JCW Aceman E Battery EV Target state of charge",
                },
            ),
            "input_text.ev_ready_by": "07:00",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_text.ev_ready_by",
        },
    )

    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )

    assert result.applied is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.ev_start"}),
    ]


def test_ev_schedule_rejects_select_target_soc_without_matching_option() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "select.ev_target_soc": FakeState("70%", {"options": ["70%", "90%"]}),
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "select.ev_target_soc",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80})))

    assert result.applied is False
    assert result.reason == "ev_target_soc_helper_unsupported"
    assert hass.services.calls == []


def test_ev_schedule_skips_every_command_when_helpers_and_start_state_match() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "on",
            "input_number.ev_target_soc": "80.01",
            "input_text.ev_ready_by": "07:00",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_text.ev_ready_by",
        },
    )

    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )

    assert result.applied is True
    assert result.reason == "already_in_desired_state"
    assert hass.services.calls == []






def test_ev_stop_does_not_press_legacy_single_button_control() -> None:
    hass = FakeHass({"button.ev_control": "unknown"})
    adapter = EVChargerAdapter(
        hass,
        {
            "ev_smart_charging_entity": "button.ev_control",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_STOP)))

    assert result.applied is False
    assert result.reason == "ev_control_unavailable"
    assert hass.services.calls == []


def test_ev_start_fails_when_disconnected() -> None:
    hass = FakeHass({"binary_sensor.ev_connected": "off", "switch.ev_start": "off"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
        },
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))
    assert result.applied is False
    assert result.reason == "ev_not_connected"
    assert hass.services.calls == []


def test_ev_start_fails_when_configured_connection_state_is_unavailable() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "unavailable",
            "switch.ev_start": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
        },
        connected_override=True,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_connected_state_unavailable"
    assert hass.services.calls == []
    assert adapter._state(None) is None


def test_ev_start_and_stop_require_confirmed_charging_feedback() -> None:
    hass = ConfirmingHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "off",
            "switch.ev_control": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
    )

    started = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))
    stopped = asyncio.run(adapter.async_execute(_action(ActionKind.EV_STOP)))

    assert started.applied is True
    assert started.reason == "ev_charging_confirmed"
    assert stopped.applied is True
    assert stopped.reason == "ev_charging_stopped_confirmed"














def test_ev_stop_disables_switch_when_vehicle_has_suspended_charging() -> None:
    hass = FakeHass(
        {
            "sensor.ev_connector_status": "SUSPENDED_EV",
            "switch.ev_charger": "on",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CHARGING: "sensor.ev_connector_status",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_set_charging(False))

    assert result.applied is True
    assert result.reason == "ev_charging_stopped_confirmed"
    assert result.command_sent is True
    assert result.safe_state_confirmed is True
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.ev_charger"})]


def test_ev_stop_confirms_stateful_control_without_charging_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected_sleep(_delay: float) -> None:
        raise AssertionError("an existing on control should be checked without waiting")

    monkeypatch.setattr(ev_adapter_module.asyncio, "sleep", unexpected_sleep)
    hass = FakeHass({"switch.ev_charger": "on"})
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.ev_charger"},
    )

    result = asyncio.run(adapter.async_set_charging(False))

    assert result.applied is True
    assert result.safe_state_confirmed is True
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.ev_charger"})]


@pytest.mark.parametrize("retries", [1, 0])
@pytest.mark.parametrize("provider_error", [False, True])
def test_ev_stop_dispatches_before_waiting_on_stale_off_switch(
    monkeypatch: pytest.MonkeyPatch, retries: int, provider_error: bool,
) -> None:
    switch = "switch.ev_charger"
    connector = "sensor.ev_connector_status"
    plugged = "binary_sensor.ev_connected"
    hass = FakeHass({switch: "off", connector: "CHARGING", plugged: "on"})
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: switch, CONF_EV_CHARGING: connector, CONF_EV_CONNECTED: plugged},
        confirmation_timeout_seconds=30, confirmation_poll_seconds=0.25, confirmation_retries=retries,
    )
    elapsed = 0.0
    dispatch_times: list[float] = []
    original_call = hass.services.async_call

    async def stop(domain, service, data, blocking=False):
        dispatch_times.append(elapsed)
        await original_call(domain, service, data, blocking)
        if provider_error:
            raise RuntimeError("provider timed out after accepting stop")
        hass.states.values[connector] = "SUSPENDED_EVSE"

    async def advance_feedback(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay
        if dispatch_times:
            hass.states.values[connector] = "SUSPENDED_EVSE"
        else:
            hass.states.values[switch] = "on"

    async def run_stop():
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "time", lambda: elapsed)
            patch.setattr(ev_adapter_module.asyncio, "sleep", advance_feedback)
            patch.setattr(hass.services, "async_call", stop)
            return await adapter.async_execute(_action(ActionKind.EV_STOP))

    result = asyncio.run(run_stop())

    assert dispatch_times == [0.0]
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": switch})]
    assert result.applied and result.command_sent and result.safe_state_confirmed
    expected_reason = (
        "ev_charging_stopped_confirmed_after_service_error" if provider_error else "ev_charging_stopped_confirmed"
    )
    assert result.reason == expected_reason


@pytest.mark.parametrize(
    ("charging", "connection", "control", "session_current", "reason"),
    [
        ("SUSPENDED_EV", "on", "off", True, "already_in_desired_state"),
        ("CHARGING", "off", "off", True, "already_in_desired_state"),
        ("Finishing", "on", "off", True, "already_in_desired_state"),
        ("warming_up", "on", "off", True, "ev_charging_confirmation_timeout"),
        ("unknown", "on", "off", True, "ev_charging_confirmation_unavailable"),
        ("unavailable", "on", "off", True, "ev_charging_confirmation_unavailable"),
        ("CHARGING", "on", "unavailable", True, "ev_control_unavailable"),
        ("CHARGING", "on", "off", False, "ev_vehicle_session_changed"),
    ],
)
def test_ev_stop_skips_dispatch_without_a_writable_unsafe_control(
    charging: str, connection: str, control: str, session_current: bool, reason: str,
) -> None:
    switch = "switch.ev_charger"
    connector = "sensor.ev_connector_status"
    plugged = "binary_sensor.ev_connected"
    hass = FakeHass({switch: control, connector: charging, plugged: connection})
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: switch, CONF_EV_CHARGING: connector, CONF_EV_CONNECTED: plugged},
        confirmation_timeout_seconds=0, confirmation_retries=0, command_guard=lambda: session_current,
    )

    result = asyncio.run(adapter.async_set_charging(False))

    assert result.reason == reason
    assert result.applied is (reason == "already_in_desired_state")
    assert bool(result.safe_state_confirmed) is result.applied
    assert not result.command_sent
    assert hass.services.calls == []


@pytest.mark.parametrize("change", [
    "unplug", "inactive", "retry", "session_changed", "unknown_then_unplug", "plugged", "detecting",
    "finishing", "late_switch", "temporary_unavailable",
])
def test_ev_stop_rechecks_feedback_and_session_before_retry(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    switch = "switch.ev_charger"
    connector = "sensor.ev_connector_status"
    plugged = "binary_sensor.ev_connected"
    unknown_feedback = change == "unknown_then_unplug"
    hass = FakeHass({
        switch: "on" if unknown_feedback or change == "late_switch" else "off",
        connector: "warming_up" if unknown_feedback else "CHARGING",
        plugged: "on",
    })
    elapsed = 0.0
    session_current = True
    dispatch_times: list[float] = []
    original_call = hass.services.async_call

    async def stop(domain, service, data, blocking=False):
        dispatch_times.append(elapsed)
        await original_call(domain, service, data, blocking)
        if len(dispatch_times) == 2:
            hass.states.values[connector] = "SUSPENDED_EVSE"
        elif change == "late_switch":
            hass.states.values[switch] = "on"
        elif change == "temporary_unavailable":
            hass.states.values[connector] = "unavailable"

    async def advance_feedback(delay: float) -> None:
        nonlocal elapsed, session_current
        elapsed += delay
        if change in {"unplug", "unknown_then_unplug"}:
            hass.states.values[plugged] = "off"
        elif change in {"inactive", "temporary_unavailable"}:
            hass.states.values[connector] = "SUSPENDED_EVSE"
        elif change == "finishing":
            hass.states.values[connector] = "Finishing"
        elif change == "late_switch":
            if elapsed >= 0.75:
                hass.states.values[connector] = "SUSPENDED_EVSE"
            if elapsed >= 1.25:
                hass.states.values[switch] = "off"
        elif change in {"plugged", "detecting"}:
            hass.states.values[plugged] = change
        elif change == "session_changed":
            session_current = False

    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: switch, CONF_EV_CHARGING: connector, CONF_EV_CONNECTED: plugged},
        confirmation_timeout_seconds=1, confirmation_poll_seconds=0.25, confirmation_retries=1,
        command_guard=lambda: session_current,
    )

    async def run_stop():
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "time", lambda: elapsed)
            patch.setattr(ev_adapter_module.asyncio, "sleep", advance_feedback)
            patch.setattr(hass.services, "async_call", stop)
            return await adapter.async_set_charging(False)

    result = asyncio.run(run_stop())

    assert dispatch_times == ([0.0, 1.0] if change in {"retry", "plugged", "detecting"} else [0.0])
    assert result.command_sent
    if change == "session_changed":
        assert not result.applied and not result.safe_state_confirmed
        assert result.reason == "ev_vehicle_session_changed"
    else:
        assert result.applied and result.safe_state_confirmed
        assert result.reason == "ev_charging_stopped_confirmed"


@pytest.mark.parametrize("compensation_feedback", ["CHARGING", "unavailable", "SUSPENDED_EVSE", "delayed"])
def test_ev_stop_checks_feedback_after_compensating_a_contradictory_off_switch(
    monkeypatch: pytest.MonkeyPatch, compensation_feedback: str,
) -> None:
    switch = "switch.ev_charger"
    connector = "sensor.ev_connector_status"
    hass = FakeHass({switch: "off", connector: "CHARGING"})
    original_call = hass.services.async_call

    async def stop(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if len(hass.services.calls) == 1:
            raise RuntimeError("stop service failed")
        if compensation_feedback != "delayed":
            hass.states.values[connector] = compensation_feedback

    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: switch, CONF_EV_CHARGING: connector},
        confirmation_timeout_seconds=1, confirmation_poll_seconds=0.25, confirmation_retries=0,
    )

    elapsed = 0.0

    async def advance_feedback(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay
        if len(hass.services.calls) == 2 and compensation_feedback == "delayed":
            hass.states.values[connector] = "SUSPENDED_EVSE"

    async def run_stop():
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "time", lambda: elapsed)
            patch.setattr(ev_adapter_module.asyncio, "sleep", advance_feedback)
            patch.setattr(hass.services, "async_call", stop)
            return await adapter.async_set_charging(False)

    result = asyncio.run(run_stop())

    assert not result.applied and result.command_sent
    assert result.reason == "ev_control_service_failed"
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": switch})] * 2
    assert result.safe_state_confirmed is (compensation_feedback in {"SUSPENDED_EVSE", "delayed"})
    assert result.rollback_succeeded is result.safe_state_confirmed






def test_ev_confirmation_failure_without_a_new_command_does_not_claim_ownership() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "off",
            "switch.ev_control": "on",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.command_sent is False
    assert result.rollback_succeeded is None
    assert hass.services.calls == []


@pytest.mark.parametrize(("switch_state", "stop_feedback", "safe"), [
    ("off", "off", True),
    ("off", "on", False),
    ("off", "unavailable", False),
    ("on", "off", None),
])
def test_start_rechecks_freshness_before_retry_and_preserves_safe_stop(switch_state, stop_feedback, safe) -> None:
    checks = 0

    def authorized() -> bool:
        nonlocal checks
        checks += 1
        return checks == 1

    hass = FakeHass({"switch.ev": switch_state, "binary_sensor.charging": "off"})
    original = hass.services.async_call

    async def read_back_stop(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if service == "turn_off":
            hass.states.values["binary_sensor.charging"] = stop_feedback

    hass.services.async_call = read_back_stop
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.ev", CONF_EV_CHARGING: "binary_sensor.charging"},
        confirmation_timeout_seconds=0, confirmation_retries=1, start_guard=authorized,
    )
    result = asyncio.run(adapter.async_set_charging(True))
    assert result.reason == "ev_grid_projection_stale"
    assert result.safe_state_confirmed is safe
    assert result.rollback_succeeded is safe
    assert [service for _, service, _ in hass.services.calls] == (
        ["turn_on", "turn_off"] if switch_state == "off" else []
    )
    assert hass.states.get("switch.ev").state == switch_state


def test_ev_retry_service_failure_still_restores_first_command() -> None:
    class RetryFailServices(FakeServices):
        turn_on_calls = 0

        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            if service == "turn_on":
                self.turn_on_calls += 1
                if self.turn_on_calls == 2:
                    raise RuntimeError("retry failed")
                self.calls.append((domain, service, data))
                return
            await super().async_call(domain, service, data, blocking)

    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "off",
            "switch.ev_control": "off",
        }
    )
    hass.services = RetryFailServices(hass.states)
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=1,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_control_service_failed"
    assert result.rollback_succeeded is True
    assert hass.services.calls[-1] == ("switch", "turn_off", {"entity_id": "switch.ev_control"})


def test_ev_switch_confirmation_timeout_is_not_downgraded_to_no_change() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "off",
            "switch.ev_control": "off",
            "input_boolean.ev_stop": "on",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=1,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_charging_confirmation_timeout"
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.ev_control"}),
        ("switch", "turn_off", {"entity_id": "switch.ev_control"}),
    ]


def test_ev_unconfirmed_compensation_retains_rollback_failure_evidence() -> None:
    class StuckControlServices(FakeServices):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            self.calls.append((domain, service, data))
            if service == "turn_on":
                self.states.values[data["entity_id"]] = "on"

    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "off",
            "switch.ev_control": "off",
        }
    )
    hass.services = StuckControlServices(hass.states)
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.command_sent is True
    assert result.rollback_succeeded is False
    assert hass.states.values["switch.ev_control"] == "on"


def test_ev_keep_on_confirms_stateful_control_without_requiring_active_charging() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "sensor.ev_charging": "fully_charged",
            "switch.ev_control": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"keep_charger_on": True})))

    assert result.applied is True
    assert result.reason == "ev_charger_enabled_for_preconditioning"
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.ev_control"})]


def test_ev_keep_on_rejects_momentary_start_control() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "button.ev_start": "unknown",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "button.ev_start",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"keep_charger_on": True})))

    assert result.applied is False
    assert result.reason == "ev_keep_on_requires_stateful_control"
    assert hass.services.calls == []


def test_ev_keep_on_prefers_persistent_charger_over_optional_start_button() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "button.ev_start": "unknown",
            "switch.ev_control": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",

            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"keep_charger_on": True})))

    assert result.applied is True
    assert result.reason == "ev_charger_enabled_for_preconditioning"
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.ev_control"})]


def test_ev_keep_on_rejects_separate_start_switch_without_persistent_control() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            "ev_charger_start_entity": "switch.ev_start",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"keep_charger_on": True})))

    assert result.applied is False
    assert result.reason == "ev_keep_on_requires_stateful_control"
    assert hass.services.calls == []


def test_ev_confirmation_accepts_matching_feedback_when_control_is_already_set() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "on",
            "switch.ev_control": "on",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is True
    assert result.reason == "already_in_desired_state"
    assert hass.services.calls == []


def test_ev_confirmation_rejects_service_failure_and_unknown_feedback() -> None:
    failed = asyncio.run(
        EVChargerAdapter(
            FailingHass(
                {
                    "binary_sensor.ev_connected": "on",
                    "binary_sensor.ev_charging": "off",
                    "switch.ev_control": "off",
                }
            ),
            {
                CONF_EV_CONNECTED: "binary_sensor.ev_connected",
                CONF_EV_CHARGING: "binary_sensor.ev_charging",
                CONF_EV_CHARGER: "switch.ev_control",
            },
            confirmation_timeout_seconds=0,
        ).async_execute(_action(ActionKind.EV_START))
    )
    unknown_hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "sensor.ev_charging": "warming_up",
            "switch.ev_start": "off",
        }
    )
    unknown = asyncio.run(
        EVChargerAdapter(
            unknown_hass,
            {
                CONF_EV_CONNECTED: "binary_sensor.ev_connected",
                CONF_EV_CHARGING: "sensor.ev_charging",
                CONF_EV_CHARGER: "switch.ev_start",
            },
            confirmation_timeout_seconds=0.002,
            confirmation_poll_seconds=0.001,
        ).async_execute(_action(ActionKind.EV_START))
    )

    assert failed.applied is False
    assert failed.reason == "ev_control_service_failed"
    assert unknown.applied is False
    assert unknown.reason == "ev_charging_confirmation_timeout"


def test_ev_confirmation_fails_when_feedback_is_unavailable() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "binary_sensor.ev_charging": "unavailable",
            "switch.ev_start": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_start",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_charging_confirmation_unavailable"


def test_ev_schedule_fails_closed_without_target_helper() -> None:
    hass = FakeHass({"binary_sensor.ev_connected": "on", "switch.ev_start": "off"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
        },
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80})))
    assert result.applied is False
    assert result.reason == "ev_target_soc_helper_not_configured"
    assert hass.services.calls == []


def test_ev_schedule_fails_closed_when_helper_service_fails() -> None:
    hass = FailingHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "input_number.ev_target_soc": "50",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.ev_target_soc",
        },
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80})))
    assert result.applied is False
    assert result.reason == "ev_target_soc_helper_unsupported"


def test_ev_schedule_preflights_helpers_before_writing_values() -> None:
    hass = PreflightHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "input_number.ev_target_soc": "50",
            "input_datetime.ev_ready_by": "06:00:00",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.ev_target_soc",
            CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ev_ready_by",
        },
    )

    result = asyncio.run(
        adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80, "ready_by": "07:00"}))
    )

    assert result.applied is False
    assert result.reason == "ev_ready_by_helper_unsupported"
    assert hass.states.values["input_number.ev_target_soc"] == "50"
    assert hass.services.calls == []


def test_ev_restore_uses_saved_persistent_switch_state() -> None:
    hass = FakeHass({"switch.ev_control": "on"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CHARGER: "switch.ev_control",
        },
    )
    result = asyncio.run(adapter.async_restore({CONF_EV_CHARGER: "off"}))
    assert result.applied is True
    assert result.reason == "ev_saved_state_restored"
    assert hass.services.calls == [
        ("switch", "turn_off", {"entity_id": "switch.ev_control"}),
    ]




def test_ev_restore_deduplicates_new_and_legacy_aliases_for_same_control() -> None:
    hass = FakeHass({"switch.ev_control": "on"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CHARGER: "switch.ev_control",
            "ev_smart_charging_entity": "switch.ev_control",
        },
    )

    result = asyncio.run(
        adapter.async_restore(
            {
                CONF_EV_CHARGER: "off",
                "ev_smart_charging_entity": "off",
            }
        )
    )

    assert result.applied is True
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.ev_control"})]


def test_ev_execute_rejects_unsupported_action_kind() -> None:
    hass = FakeHass({})
    adapter = EVChargerAdapter(hass, {})

    result = asyncio.run(adapter.async_execute(_action(ActionKind.SET_HVAC)))

    assert result.applied is False
    assert result.reason == "unsupported_ev_action"


def test_ev_restore_without_saved_state_stops_as_fallback() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "off",
            "switch.ev_stop": "on",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_stop",
        },
    )

    result = asyncio.run(adapter.async_restore())

    assert result.applied is True
    assert result.reason == "ev_charging_stopped_confirmed"
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.ev_stop"})]


def test_disconnected_ev_with_off_persistent_control_is_already_safely_stopped() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "off",
            "sensor.ev_connector": "AVAILABLE",
            "switch.ev_charger": "off",
            "button.ev_start": "unknown",
            "button.ev_stop": "unknown",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "sensor.ev_connector",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
    )

    result = asyncio.run(adapter.async_set_charging(False))

    assert result.applied is True
    assert result.reason == "already_in_desired_state"
    assert result.safe_state_confirmed is True
    assert result.command_sent is False
    assert hass.services.calls == []


def test_inactive_connected_ev_with_off_persistent_control_is_already_safe() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "sensor.ev_connector": "SUSPENDED_EV",
            "switch.ev_charger": "off",
        }
    )
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "sensor.ev_connector",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_set_charging(False))

    assert result.safe_state_confirmed is True
    assert hass.services.calls == []












def test_ev_restore_reports_unrestorable_saved_state() -> None:
    hass = FakeHass({"sensor.ev": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "sensor.ev"})

    result = asyncio.run(adapter.async_restore({CONF_EV_CHARGER: "on"}))

    assert result.applied is False
    assert result.reason == "ev_control_domain_unsupported"
    assert hass.services.calls == []


def test_ev_restore_invalid_persistent_control_falls_back_to_safe_stop() -> None:
    hass = FakeHass({"sensor.ev": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "sensor.ev"})

    result = asyncio.run(adapter.async_restore({CONF_EV_CHARGER: "on"}))

    assert result.applied is False
    assert result.reason == "ev_control_domain_unsupported"
    assert result.rollback_succeeded is False
    assert hass.services.calls == []


def test_ev_native_connected_helper_blocks_manual_start_when_disconnected() -> None:
    hass = FakeHass({"switch.ev_start": "off"})
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.ev_start"},
        connected_override=False,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_not_connected"
    assert hass.services.calls == []


def test_ev_start_requires_configured_start_control() -> None:
    hass = FakeHass({"binary_sensor.ev_connected": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CONNECTED: "binary_sensor.ev_connected"})

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_start_control_not_configured"


def test_ev_stop_requires_configured_stop_control() -> None:
    hass = FakeHass({})
    adapter = EVChargerAdapter(hass, {})

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_STOP)))

    assert result.applied is False
    assert result.reason == "ev_stop_control_not_configured"


def test_ev_schedule_requires_ready_by_helper() -> None:
    hass = FakeHass({"binary_sensor.ev_connected": "on", "switch.ev_start": "off"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"ready_by": "07:00"})))

    assert result.applied is False
    assert result.reason == "ev_ready_by_helper_not_configured"


def test_ev_schedule_rejects_unsupported_target_helper_domain() -> None:
    hass = FakeHass({"binary_sensor.ev_connected": "on", "switch.ev_start": "off", "sensor.target": "50"})
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.target",
        },
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"target_soc_percent": 80})))

    assert result.applied is False
    assert result.reason == "ev_target_soc_helper_unsupported"


def test_ev_controls_fail_closed_for_unavailable_and_unsupported_domains() -> None:
    missing = asyncio.run(
        EVChargerAdapter(FakeHass({}), {CONF_EV_CHARGER: "switch.ev_start"}).async_execute(
            _action(ActionKind.EV_START)
        )
    )
    unsupported = asyncio.run(
        EVChargerAdapter(
            FakeHass({"sensor.ev_start": "off"}), {CONF_EV_CHARGER: "sensor.ev_start"}
        ).async_execute(_action(ActionKind.EV_START))
    )

    assert missing.reason == "ev_control_unavailable"
    assert unsupported.reason == "ev_control_domain_unsupported"


def test_ev_control_service_errors_fail_closed() -> None:
    button = asyncio.run(
        EVChargerAdapter(
            FailingHass({"button.ev_start": "off"}), {CONF_EV_CHARGER: "button.ev_start"}
        ).async_execute(_action(ActionKind.EV_START))
    )
    switch = asyncio.run(
        EVChargerAdapter(
            FailingHass({"switch.ev_start": "off"}), {CONF_EV_CHARGER: "switch.ev_start"}
        ).async_execute(_action(ActionKind.EV_START))
    )

    assert button.reason == "ev_control_domain_unsupported"
    assert button.command_sent is False
    assert button.rollback_succeeded is None
    assert switch.reason == "ev_control_service_failed"
    assert switch.command_sent is True
    assert switch.rollback_succeeded is False


def test_ev_start_service_error_waits_for_delayed_feedback_before_rollback() -> None:
    class AcceptedThenRaisedServices(FakeServices):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            self.calls.append((domain, service, data))

            async def delayed_feedback() -> None:
                await asyncio.sleep(0.002)
                self.states.values["sensor.ev_connector_status"] = "CHARGING"

            asyncio.create_task(delayed_feedback())
            raise RuntimeError("provider timed out after accepting command")

    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "sensor.ev_connector_status": "SUSPENDED_EVSE",
            "switch.ev_start": "off",
            "button.ev_stop": "unknown",
        }
    )
    hass.services = AcceptedThenRaisedServices(hass.states)
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "sensor.ev_connector_status",
            CONF_EV_CHARGER: "switch.ev_start",
        },
        confirmation_timeout_seconds=0.02,
        confirmation_poll_seconds=0.001,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is True
    assert result.reason == "ev_charging_confirmed_after_service_error"
    assert result.command_sent is True
    assert result.rollback_succeeded is None
    assert hass.services.calls == [("switch", "turn_on", {"entity_id": "switch.ev_start"})]




def test_ev_stateful_stop_service_error_confirms_control_and_feedback() -> None:
    class AcceptedThenRaisedServices(FakeServices):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            await super().async_call(domain, service, data, blocking)
            self.states.values["binary_sensor.ev_charging"] = "off"
            raise RuntimeError("provider timed out after accepting stop")

    hass = FakeHass(
        {
            "binary_sensor.ev_charging": "on",
            "switch.ev_charger": "on",
        }
    )
    hass.services = AcceptedThenRaisedServices(hass.states)
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_CHARGER: "switch.ev_charger",
        },
        confirmation_timeout_seconds=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_STOP)))

    assert result.applied is True
    assert result.reason == "ev_charging_stopped_confirmed_after_service_error"
    assert result.safe_state_confirmed is True
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.ev_charger"})]


def test_ev_control_service_exception_restores_a_mutated_switch() -> None:
    class ApplyThenRaiseServices(FakeServices):
        async def async_call(
            self,
            domain: str,
            service: str,
            data: dict[str, Any],
            blocking: bool = False,
        ) -> None:
            await super().async_call(domain, service, data, blocking)
            if len(self.calls) == 1:
                raise RuntimeError("service failed after starting charger")

    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_control": "off",
        }
    )
    hass.services = ApplyThenRaiseServices(hass.states)
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_control",
        },
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
    )

    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))

    assert result.applied is False
    assert result.reason == "ev_control_service_failed"
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert result.safe_state_confirmed is True
    assert hass.states.values["switch.ev_control"] == "off"
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.ev_control"}),
        ("switch", "turn_off", {"entity_id": "switch.ev_control"}),
    ]


def test_ev_schedule_writes_all_supported_helper_domains() -> None:
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "switch.ev_start": "off",
            "input_datetime.ev_ready_by": "06:00:00",
            "time.ev_ready_by": "06:00",
        }
    )
    datetime_adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ev_ready_by",
        },
    )
    time_adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGER: "switch.ev_start",
            CONF_EV_SMART_CHARGING_READY_BY: "time.ev_ready_by",
        },
    )

    assert asyncio.run(datetime_adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"ready_by": "07:00"}))).applied
    hass.states.values["switch.ev_start"] = "off"
    assert asyncio.run(time_adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"ready_by": "08:00"}))).applied

    assert (
        "input_datetime",
        "set_datetime",
        {"entity_id": "input_datetime.ev_ready_by", "time": "07:00"},
    ) in hass.services.calls
    assert ("time", "set_value", {"entity_id": "time.ev_ready_by", "value": "08:00"}) in hass.services.calls


def test_ev_value_match_helpers_handle_invalid_values() -> None:
    adapter = EVChargerAdapter(
        FakeHass(
            {
                "input_number.bad": "not-number",
                "input_datetime.bad": "not-time",
                "time.bad": "also-bad",
                "input_text.note": "hello",
                "select.unsupported": "hello",
                "select.no_match": FakeState("hello", {"options": ["hello", "world"]}),
                "unknown.entity": "on",
            }
        ),
        {},
    )

    assert adapter._entity_value_matches("input_number.bad", 10) is False
    assert adapter._entity_value_matches("input_datetime.bad", "07:00") is False
    assert adapter._entity_value_matches("time.bad", "07:00") is False
    assert adapter._entity_value_matches("input_text.note", "hello") is True
    assert adapter._entity_value_matches("select.unsupported", "hello") is True
    assert adapter._entity_value_matches("unknown.entity", "on") is False
    assert adapter._select_option_for_value("select.unsupported", "hello") == "hello"
    assert adapter._select_option_for_value("select.missing", "hello") is None
    assert adapter._select_option_for_value("select.no_match", "missing") is None
    assert adapter._can_set_entity_value(None) is False


def test_native_schedule_and_manual_commands_control_charger_directly() -> None:
    hass = FakeHass({"switch.charger": "off"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger"})

    start = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"charging_required_now": True})))
    stop = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"charging_required_now": False})))
    manual_start = asyncio.run(adapter.async_set_charging(True))
    manual_stop = asyncio.run(adapter.async_set_charging(False))

    assert start.applied is True
    assert stop.applied is True
    assert manual_start.applied is True
    assert manual_stop.applied is True
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.charger"}),
        ("switch", "turn_off", {"entity_id": "switch.charger"}),
        ("switch", "turn_on", {"entity_id": "switch.charger"}),
        ("switch", "turn_off", {"entity_id": "switch.charger"}),
    ]


def test_ev_dispatch_timeout_accepts_observed_feedback_without_retry(monkeypatch: Any) -> None:
    from custom_components.ha_energy_planner import adapter_helpers

    monkeypatch.setattr(adapter_helpers, "DEVICE_SERVICE_TIMEOUT_SECONDS", 0.005)
    hass = FakeHass(
        {
            "binary_sensor.ev_connected": "on",
            "sensor.feedback": "SUSPENDED_EVSE",
            "switch.ev": "off",
            "button.stop": "unknown",
        }
    )
    calls: list[str] = []

    async def accepted(domain: str, service: str, data: dict[str, Any], blocking: bool = False) -> None:
        calls.append(data["entity_id"])
        hass.states.values["sensor.feedback"] = "CHARGING"
        await asyncio.Event().wait()

    hass.services.async_call = accepted
    adapter = EVChargerAdapter(
        hass,
        {
            CONF_EV_CONNECTED: "binary_sensor.ev_connected",
            CONF_EV_CHARGING: "sensor.feedback",
            CONF_EV_CHARGER: "switch.ev",
        },
        confirmation_timeout_seconds=0.02,
        confirmation_poll_seconds=0.001,
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START)))
    assert result.applied and result.command_sent
    assert result.reason == "ev_charging_confirmed_after_service_error"
    assert calls == ["switch.ev"]


@pytest.mark.parametrize("domain", ["button", "input_button"])
def test_ev_buttons_never_dispatch_or_claim_command_sent(domain: str) -> None:
    entity_id = f"{domain}.start"
    hass = FakeHass({entity_id: "unavailable"})
    adapter = EVChargerAdapter(hass, {})
    result = asyncio.run(adapter._async_call_control(entity_id, turn_on=True))
    assert not result.applied
    assert not result.command_sent
    assert result.reason == "ev_control_unavailable"
    assert hass.services.calls == []
    hass.states.values[entity_id] = "unknown"
    recovered = asyncio.run(adapter._async_call_control(entity_id, turn_on=True))
    assert not recovered.applied
    assert hass.services.calls == []


@pytest.mark.parametrize("saved", [{CONF_EV_CHARGER: "unknown"}, {"ev_charger_start_entity": "off"}])
def test_ev_restore_invalid_snapshot_safely_stops_the_configured_switch(saved) -> None:
    hass = FakeHass({"switch.charger": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger"})
    result = asyncio.run(adapter.async_restore(saved))
    assert result.applied and result.safe_state_confirmed
    assert result.reason == "ev_saved_state_safe_stop"
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.charger"})]


def test_ev_restore_snapshot_cannot_touch_conflicting_legacy_alias() -> None:
    hass = FakeHass({"switch.current": "on", "switch.legacy": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.current",
                                          "ev_smart_charging_entity": "switch.legacy"})
    result = asyncio.run(adapter.async_restore({"ev_smart_charging_entity": "off"}))
    assert result.applied and result.safe_state_confirmed
    assert hass.states.values["switch.legacy"] == "on"
    assert hass.services.calls == [("switch", "turn_off", {"entity_id": "switch.current"})]


def test_ev_recovery_rejects_non_stateful_snapshot_targets() -> None:
    hass = FakeHass({"sensor.invalid": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "sensor.invalid"})
    assert asyncio.run(adapter._async_restore_control_snapshot({CONF_EV_CHARGER: "off"})) == (False, False)
    assert asyncio.run(adapter._async_control_proves_safe("sensor.invalid")) is False
    assert asyncio.run(adapter._async_control_proves_safe(None)) is False
    assert not hass.services.calls


def test_ev_failed_stop_retains_uncertainty_if_mapping_disappears_during_dispatch() -> None:
    hass = FakeHass({"switch.charger": "on"})
    data = {CONF_EV_CHARGER: "switch.charger"}
    async def lost_control(domain, service, service_data, blocking=False):
        data.clear()
        raise RuntimeError("configuration changed during dispatch")
    hass.services.async_call = lost_control
    adapter = EVChargerAdapter(hass, data, confirmation_timeout_seconds=0)
    result = asyncio.run(adapter.async_set_charging(False))
    assert not result.applied and result.command_sent
    assert result.rollback_succeeded is False
    assert hass.states.values["switch.charger"] == "on"


def test_ev_legacy_ready_by_only_schedule_still_uses_the_charger_switch() -> None:
    hass = FakeHass({"switch.charger": "off", "input_datetime.ready_by": "06:00:00"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger",
        CONF_EV_SMART_CHARGING_READY_BY: "input_datetime.ready_by"})
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {"ready_by": "07:00"})))
    assert result.applied
    assert hass.services.calls[-1] == ("switch", "turn_on", {"entity_id": "switch.charger"})
    assert asyncio.run(adapter._async_set_entity_value("sensor.unsupported", 80)) is False


@pytest.mark.parametrize("kind", [ActionKind.EV_START, ActionKind.EV_SCHEDULE])
@pytest.mark.parametrize("failed_stop", [False, True])
@pytest.mark.parametrize("service_error", [False, True])
def test_ev_start_lease_expiry_stops_without_retry(monkeypatch, kind, failed_stop, service_error) -> None:
    """A start waiting for feedback cannot outlive its allocation or retry it."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass({"switch.charger": "off", "sensor.feedback": "SUSPENDED_EVSE"})
    original_call = hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        if service == "turn_off" and failed_stop:
            hass.services.calls.append((domain, service, data))
            raise RuntimeError("stop rejected")
        await original_call(domain, service, data, blocking)
        if service == "turn_on" and service_error:
            raise RuntimeError("uncertain start completion")

    async def sleep_until_expired(_seconds):
        clock[0] = now + timedelta(seconds=2)
        # Feedback arrives at the same time that authority expires. It cannot
        # turn this into a successful start, even when it says CHARGING.
        hass.states.values["sensor.feedback"] = "CHARGING"

    hass.services.async_call = dispatch
    monkeypatch.setattr(ev_adapter_module.asyncio, "sleep", sleep_until_expired)
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.feedback"},
        confirmation_timeout_seconds=30, confirmation_retries=3,
    )
    result = asyncio.run(adapter.async_execute(_action(kind, {
        "charging_required_now": True, "charge_lease_until": (now + timedelta(seconds=1)).isoformat(),
    })))

    assert result.reason == "ev_allocation_expired"
    assert not result.applied and result.command_sent
    assert result.safe_state_confirmed is (not failed_stop)
    assert result.rollback_succeeded is (not failed_stop)
    assert [service for _, service, _ in hass.services.calls] == ["turn_on", "turn_off"]
    assert hass.states.values["switch.charger"] == ("on" if failed_stop else "off")


@pytest.mark.parametrize("feedback", [False, True])
@pytest.mark.parametrize("service_error", [False, True])
@pytest.mark.parametrize("keep_on", [False, True])
def test_ev_start_dispatch_finishing_after_lease_is_compensated(
    monkeypatch, feedback, service_error, keep_on,
) -> None:
    """Late service success and late feedback both require an immediate stop."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass({"switch.charger": "off", "sensor.feedback": "SUSPENDED_EVSE"})
    original_call = hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if service == "turn_on":
            clock[0] = now + timedelta(seconds=2)
            hass.states.values["sensor.feedback"] = "CHARGING"
            if service_error:
                raise RuntimeError("uncertain service completion")

    hass.services.async_call = dispatch
    mapping = {CONF_EV_CHARGER: "switch.charger"}
    if feedback:
        mapping[CONF_EV_CHARGING] = "sensor.feedback"
    adapter = EVChargerAdapter(hass, mapping, confirmation_timeout_seconds=0)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": (now + timedelta(seconds=1)).isoformat(),
        "keep_charger_on": keep_on,
    })))

    assert not result.applied and result.command_sent and result.safe_state_confirmed
    assert result.reason == "ev_allocation_expired"
    assert [service for _, service, _ in hass.services.calls] == ["turn_on", "turn_off"]


def test_ev_start_expired_before_dispatch_leaves_manual_control_alone(monkeypatch) -> None:
    now = datetime.now(UTC)
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: now)
    hass = FakeHass({"switch.charger": "on"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger"})
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": now.isoformat(),
    })))

    assert not result.applied and not result.command_sent
    assert result.reason == "ev_allocation_expired"
    assert not hass.services.calls


def test_ev_start_does_not_retry_after_lease_expires_between_attempts(monkeypatch) -> None:
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass({"switch.charger": "off", "sensor.feedback": "SUSPENDED_EVSE"})
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.feedback"},
        confirmation_retries=3,
    )

    async def timeout(entity_id, enabled, **kwargs):
        if enabled:
            clock[0] = now + timedelta(seconds=2)
            return "timeout"
        return "confirmed"

    monkeypatch.setattr(adapter, "_async_confirm_state", timeout)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": (now + timedelta(seconds=1)).isoformat(),
    })))

    assert not result.applied and result.safe_state_confirmed
    assert result.reason == "ev_allocation_expired"
    assert [service for _, service, _ in hass.services.calls] == ["turn_on", "turn_off"]


def test_ev_adopted_active_control_is_stopped_when_lease_expires(monkeypatch) -> None:
    """An already-on start still adopts a bounded allocation while confirming."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass({"switch.charger": "on", "sensor.feedback": "SUSPENDED_EVSE"})

    async def expire(_seconds):
        clock[0] = now + timedelta(seconds=2)

    monkeypatch.setattr(ev_adapter_module.asyncio, "sleep", expire)
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.feedback"},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": (now + timedelta(seconds=1)).isoformat(),
    })))

    assert not result.applied and result.command_sent and result.safe_state_confirmed
    assert result.reason == "ev_allocation_expired"
    assert [service for _, service, _ in hass.services.calls] == ["turn_off"]


@pytest.mark.parametrize("stage", ["before_dispatch", "number_dispatch", "number_confirmation"])
@pytest.mark.parametrize("initial_control", ["on", "off"])
def test_ev_variable_limit_cannot_cross_start_lease(monkeypatch, stage, initial_control) -> None:
    """An expired allocation cannot raise an active charger's power setpoint."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    attrs = {"min": 1, "max": 7, "step": 1, "unit_of_measurement": "kW"}
    hass = FakeHass({"switch.charger": initial_control,
                     "number.limit": FakeState("3", attrs, "number.limit")})
    original_call = hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(
                "3" if stage == "number_confirmation" else str(data["value"]), attrs, "number.limit",
            )
            if stage == "number_dispatch":
                clock[0] = now + timedelta(seconds=2)

    async def expire(_seconds):
        clock[0] = now + timedelta(seconds=2)

    hass.services.async_call = dispatch
    monkeypatch.setattr(ev_adapter_module.asyncio, "sleep", expire)
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", "ev_power_limit_entity": "number.limit"},
        power_options={"ev_limit_min": 1, "ev_limit_max": 7},
    )
    lease = now if stage == "before_dispatch" else now + timedelta(seconds=1)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": lease.isoformat(),
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert not result.applied and result.reason == "ev_allocation_expired"
    if stage == "before_dispatch":
        assert not result.command_sent and not hass.services.calls
        assert hass.states.values["switch.charger"] == initial_control
    else:
        assert result.command_sent and result.safe_state_confirmed
        assert [service for _, service, _ in hass.services.calls] == ["set_value", "turn_off"]
        assert hass.states.values["switch.charger"] == "off"


def test_ev_legacy_helper_delay_cannot_start_after_allocation_expires(monkeypatch) -> None:
    """Compatibility helper writes can finish after the outer preflight check."""
    now = datetime.now(UTC)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    hass = FakeHass({"switch.charger": "off", "input_number.target": "70"})
    original_call = hass.services.async_call

    async def delayed_helper(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        clock[0] = now + timedelta(seconds=2)

    hass.services.async_call = delayed_helper
    adapter = EVChargerAdapter(hass, {
        CONF_EV_CHARGER: "switch.charger", CONF_EV_SMART_CHARGING_TARGET_SOC: "input_number.target",
    })
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_SCHEDULE, {
        "target_soc_percent": 80, "charge_lease_until": (now + timedelta(seconds=1)).isoformat(),
    })))

    assert not result.applied and result.reason == "ev_allocation_expired"
    assert hass.states.values["switch.charger"] == "off"
    assert hass.services.calls == [("input_number", "set_value", {"entity_id": "input_number.target", "value": 80})]


def test_ev_expired_number_write_preserves_active_charger_setpoint(monkeypatch) -> None:
    """The number writer independently rejects an expired deferred request."""
    now = datetime.now(UTC)
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: now)
    attrs = {"min": 1, "max": 7, "step": 1, "unit_of_measurement": "kW"}
    hass = FakeHass({"switch.charger": "on", "number.limit": FakeState("3", attrs, "number.limit")})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger"})

    assert not asyncio.run(adapter._async_write_number("number.limit", 6, valid_until=now))
    assert hass.states.get("number.limit").state == "3"
    assert hass.states.values["switch.charger"] == "on"
    assert not hass.services.calls


@pytest.mark.parametrize("current_limit", ["3", "6"])
def test_guarded_ev_lease_expiring_during_number_preflight_leaves_prior_charge_running(monkeypatch, current_limit):
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=1)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    attrs = {"min": 1, "max": 7, "step": 1, "unit_of_measurement": "kW"}
    hass = FakeHass({"switch.charger": "on", "number.limit": FakeState(current_limit, attrs, "number.limit")})

    def start_authorized():
        clock[0] = lease
        return True

    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", "ev_power_limit_entity": "number.limit"},
        power_options={"ev_limit_min": 1, "ev_limit_max": 7}, start_guard=start_authorized,
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": lease.isoformat(),
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert result.reason == "ev_allocation_expired"
    assert not result.applied and not result.command_sent
    assert hass.states.get("number.limit").state == current_limit
    assert hass.states.get("switch.charger").state == "on"
    assert not hass.services.calls


@pytest.mark.parametrize("stage", ["start_entry", "before_switch", "after_switch"])
def test_guarded_ev_lease_expiring_after_confirmed_cap_stops_and_restores(monkeypatch, stage):
    now = datetime.now(UTC)
    lease = now + timedelta(seconds=1)
    clock = [now]
    monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: clock[0])
    attrs = {"min": 1, "max": 7, "step": 1, "unit_of_measurement": "kW"}
    prior_charge = "off" if stage == "after_switch" else "on"
    hass = FakeHass({
        "switch.charger": prior_charge, "sensor.feedback": prior_charge,
        "number.limit": FakeState("3", attrs, "number.limit"),
    })
    original_call = hass.services.async_call

    async def dispatch(domain, service, data, blocking=False):
        await original_call(domain, service, data, blocking)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
        if service == "turn_on":
            hass.states.values["sensor.feedback"] = "on"
            clock[0] = lease
        if service == "turn_off":
            hass.states.values["sensor.feedback"] = "off"

    def start_authorized():
        if stage == "before_switch" and hass.services.calls:
            clock[0] = lease
        return True

    hass.services.async_call = dispatch
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.feedback",
               "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0, confirmation_retries=0, start_guard=start_authorized,
        power_options={"ev_limit_min": 1, "ev_limit_max": 7},
    )
    original_start = adapter._async_start

    async def start(action):
        if stage == "start_entry":
            clock[0] = lease
        return await original_start(action)

    monkeypatch.setattr(adapter, "_async_start", start)
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "charge_lease_until": lease.isoformat(),
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert result.reason == "ev_allocation_expired"
    assert not result.applied and result.command_sent
    assert result.safe_state_confirmed and result.rollback_succeeded
    assert [service for _, service, _ in hass.services.calls] == [
        "set_value", *(["turn_on"] if stage == "after_switch" else []), "turn_off", "set_value",
    ]
    assert hass.states.get("sensor.feedback").state == "off"
    assert float(hass.states.get("number.limit").state) == 3


@pytest.mark.parametrize("status", ["SUSPENDED_EV", "SuspendedEV"])
@pytest.mark.parametrize("kind", [ActionKind.EV_START, ActionKind.EV_SCHEDULE])
def test_vehicle_refusal_prevents_all_writes(status, kind):
    hass = FakeHass({"switch.charger": "off", "sensor.status": status})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status"})
    action = _action(kind, {"power_limit": {"value": 3}, "target_soc_percent": 80})
    result = asyncio.run(adapter.async_execute(action))
    assert result.reason == "ev_vehicle_suspended"
    assert not result.applied and not result.command_sent
    assert hass.services.calls == []


@pytest.mark.parametrize("service_error", [False, True])
@pytest.mark.parametrize("stop_confirmed", [False, True])
@pytest.mark.parametrize("initial_permission", ["off", "on"])
def test_refusal_during_confirmation_stops_once_without_retry(service_error, stop_confirmed, initial_permission):
    hass = FakeHass({"switch.charger": initial_permission, "sensor.status": "SUSPENDED_EVSE"})
    original = hass.services.async_call

    async def refuse(domain, service, data, **kwargs):
        if service == "turn_off" and not stop_confirmed:
            hass.services.calls.append((domain, service, data))
            return
        await original(domain, service, data, **kwargs)
        if service == "turn_on":
            hass.states.values["sensor.status"] = "SuspendedEV"
            if service_error:
                raise RuntimeError("accepted but response failed")

    # When permission is already on, refusal can arrive during the wait itself.
    if initial_permission == "on":
        hass.states.values["sensor.status"] = "SUSPENDED_EVSE"
        original_get = hass.states.get
        reads = 0
        def feedback(entity):
            nonlocal reads
            if entity == "sensor.status":
                reads += 1
                if reads >= 4:
                    hass.states.values[entity] = "SuspendedEV"
            return original_get(entity)
        hass.states.get = feedback
    hass.services.async_call = refuse
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status"},
                               confirmation_timeout_seconds=.02, confirmation_poll_seconds=.001,
                               confirmation_retries=3)
    result = asyncio.run(adapter.async_set_charging(True))
    assert result.reason == "ev_vehicle_suspended"
    assert not result.applied
    assert result.safe_state_confirmed is stop_confirmed
    assert sum(call[1] == "turn_on" for call in hass.services.calls) <= 1
    assert sum(call[1] == "turn_off" for call in hass.services.calls) == 1


@pytest.mark.parametrize("status", ["SUSPENDED_EVSE", "SuspendedEVSE"])
def test_evse_suspension_does_not_block_start(status):
    hass = ConfirmingHass({"switch.charger": "off", "binary_sensor.ev_charging": status})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger",
                                    CONF_EV_CHARGING: "binary_sensor.ev_charging"})
    assert asyncio.run(adapter.async_set_charging(True)).applied


def test_vehicle_refusal_allows_stateful_keep_on_without_claiming_charging():
    hass = FakeHass({"switch.charger": "off", "sensor.status": "SUSPENDED_EV"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status"})
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"keep_charger_on": True})))
    assert result.applied and result.reason == "ev_charger_enabled_for_preconditioning"
    assert hass.states.values["sensor.status"] == "SUSPENDED_EV"


def test_refusal_arriving_during_power_limit_write_compensates_and_reports_final_readback():
    hass = FakeHass({"switch.charger": "on", "sensor.status": "SUSPENDED_EVSE",
                     "number.limit": FakeState("6", {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1},
                                               entity_id="number.limit")})
    original = hass.services.async_call
    async def refuse(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            # Preserve the number's metadata as HA would.
            hass.states.values["number.limit"] = FakeState("3", {"unit_of_measurement": "kW",
                                                                "min": 1, "max": 6, "step": 1},
                                                         entity_id="number.limit")
            hass.states.values["sensor.status"] = "SuspendedEV"
        elif service == "turn_off":
            hass.states.values["sensor.status"] = "SUSPENDED_EVSE"
    hass.services.async_call = refuse
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status",
                                     "ev_power_limit_entity": "number.limit"}, confirmation_timeout_seconds=0,
                               power_options={"ev_limit_min": 1, "ev_limit_max": 6})
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 3, "unit": "kW", "physical_power_kw": 3}})))
    assert result.reason == "ev_vehicle_suspended" and not result.applied
    assert result.command_sent and result.safe_state_confirmed
    assert result.post_state[CONF_EV_CHARGER] == "off"
    assert result.post_state["vehicle_refusal_feedback"] == "SuspendedEV"
    assert [call[1] for call in hass.services.calls] == ["set_value", "turn_off"]


@pytest.mark.parametrize("feedback", ["off", "unavailable"])
def test_stale_start_requires_stopped_feedback_before_restoring_higher_power_limit(feedback):
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "off",
        "sensor.status": feedback,
        "number.limit": FakeState("6", attrs, "number.limit"),
    })
    current = True
    original = hass.services.async_call

    async def power_write(domain, service, data, **kwargs):
        nonlocal current
        await original(domain, service, data, **kwargs)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
            current = False

    hass.services.async_call = power_write
    adapter = EVChargerAdapter(
        hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status",
               "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
        start_guard=lambda: current,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 3, "unit": "kW", "physical_power_kw": 3},
    })))

    assert result.reason == "ev_grid_projection_stale"
    assert result.rollback_succeeded is (feedback == "off")
    assert [(domain, data["value"]) for domain, _, data in hass.services.calls] == (
        [("number", 3), ("number", 6)] if feedback == "off" else [("number", 3)]
    )


@pytest.mark.parametrize("changed_limit", ["5", "unavailable"])
def test_guarded_start_rechecks_power_limit_before_retry(changed_limit):
    """Reject a lost limit readback even before a listener invalidates the plan."""
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "off",
        "sensor.status": "off",
        "number.limit": FakeState("6", attrs, "number.limit"),
    })
    original = hass.services.async_call

    async def change_limit_after_start(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
        elif service == "turn_on":
            hass.states.values["number.limit"] = FakeState(changed_limit, attrs, "number.limit")

    hass.services.async_call = change_limit_after_start
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status", "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        confirmation_retries=1,
        start_guard=lambda: True,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 3, "unit": "kW", "physical_power_kw": 3},
    })))

    assert result.reason == "ev_grid_projection_stale"
    assert not result.applied and result.safe_state_confirmed
    assert result.rollback_succeeded is (changed_limit != "unavailable")
    assert [service for _, service, _ in hass.services.calls] == ["set_value", "turn_on", "turn_off"]
    assert hass.states.values["number.limit"].state == changed_limit


@pytest.mark.parametrize("service_error", [False, True])
@pytest.mark.parametrize("readback", ["3", "5", "unavailable"])
def test_guarded_start_requires_cap_at_charging_confirmation(service_error, readback):
    """Successful charging feedback must still be limited to the reserved cap."""
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "off",
        "sensor.status": "off",
        "number.limit": FakeState("6", attrs, "number.limit"),
    })
    original = hass.services.async_call

    async def confirm_feedback(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
        elif service == "turn_on":
            hass.states.values["number.limit"] = FakeState(readback, attrs, "number.limit")
            hass.states.values["sensor.status"] = "on"
            if service_error:
                raise RuntimeError("start service reported an error after applying")
        elif service == "turn_off":
            hass.states.values["sensor.status"] = "off"

    hass.services.async_call = confirm_feedback
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status", "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
        start_guard=lambda: True,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 3, "unit": "kW", "physical_power_kw": 3},
    })))

    calls = [service for _, service, _ in hass.services.calls]
    if readback == "3":
        assert result.applied
        assert calls == ["set_value", "turn_on"]
    else:
        assert not result.applied and result.reason == "ev_grid_projection_stale"
        assert result.safe_state_confirmed and calls == ["set_value", "turn_on", "turn_off"]
        assert hass.states.values["sensor.status"] == "off"
    assert hass.states.values["number.limit"].state == readback


def test_guarded_start_preserves_a_lower_manual_limit_on_a_running_charger():
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "on",
        "sensor.status": "on",
        "number.limit": FakeState("5", attrs, "number.limit"),
    })
    original = hass.services.async_call

    async def write_device(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
        elif service == "turn_off":
            hass.states.values["sensor.status"] = "off"

    def authorized():
        if not hass.services.calls:
            return True
        hass.states.values["number.limit"] = FakeState("3", attrs, "number.limit")
        return False

    hass.services.async_call = write_device
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status", "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        start_guard=authorized,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert result.reason == "ev_grid_projection_stale"
    assert result.rollback_succeeded and result.safe_state_confirmed is None
    assert hass.states.get("switch.charger").state == "on"
    assert hass.states.values["number.limit"].state == "3"
    assert [service for _, service, _ in hass.services.calls] == ["set_value"]


@pytest.mark.parametrize(("applied_metadata", "restored_metadata", "stop_confirmed", "expected_services"), [
    ({}, {}, None, ["set_value", "set_value"]),
    ({}, {"unit_of_measurement": "A"}, True, ["set_value", "set_value", "turn_off"]),
    ({}, {"step": 2}, True, ["set_value", "set_value", "turn_off"]),
    ({}, {"max": 3}, True, ["set_value", "set_value", "turn_off"]),
    ({}, {"unit_of_measurement": "A"}, False, ["set_value", "set_value", "turn_off", "turn_off"]),
    ({"min": 0, "step": 3}, {}, True, ["set_value", "turn_off"]),
])
def test_guarded_start_validates_restore_limit_metadata(
    applied_metadata, restored_metadata, stop_confirmed, expected_services,
):
    """Numeric readback alone cannot prove a lower rollback limit on an active charger."""
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "on",
        "sensor.status": "on",
        "number.limit": FakeState("4", attrs, "number.limit"),
    })
    original = hass.services.async_call

    async def write_device(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            metadata = restored_metadata if data["value"] == 4 else applied_metadata
            hass.states.values["number.limit"] = FakeState(str(data["value"]), {**attrs, **metadata}, "number.limit")
        elif service == "turn_off" and stop_confirmed:
            hass.states.values["sensor.status"] = "off"

    hass.services.async_call = write_device
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status", "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
        start_guard=lambda: not hass.services.calls,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert result.reason == "ev_grid_projection_stale"
    assert not result.applied and result.command_sent
    assert result.safe_state_confirmed is stop_confirmed
    assert result.rollback_succeeded is (stop_confirmed is None)
    assert [service for _, service, _ in hass.services.calls] == expected_services


@pytest.mark.parametrize("changed_metadata", [{"step": 2}, {"unit_of_measurement": "A"}])
@pytest.mark.parametrize("stop_confirmed", [False, True])
def test_guarded_start_treats_unchanged_limit_with_invalid_metadata_as_unverified(changed_metadata, stop_confirmed):
    attrs = {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1}
    hass = FakeHass({
        "switch.charger": "on",
        "sensor.status": "on",
        "number.limit": FakeState("3", attrs, "number.limit"),
    })
    original = hass.services.async_call

    async def write_device(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "number":
            hass.states.values["number.limit"] = FakeState(str(data["value"]), attrs, "number.limit")
        elif service == "turn_off" and stop_confirmed:
            hass.states.values["sensor.status"] = "off"

    def authorized():
        if hass.services.calls:
            hass.states.values["number.limit"] = FakeState("6", {**attrs, **changed_metadata}, "number.limit")
        return True

    hass.services.async_call = write_device
    adapter = EVChargerAdapter(
        hass,
        {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status", "ev_power_limit_entity": "number.limit"},
        confirmation_timeout_seconds=0,
        confirmation_retries=0,
        start_guard=authorized,
        power_options={"ev_limit_min": 1, "ev_limit_max": 6},
    )
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 6, "unit": "kW", "physical_power_kw": 6},
    })))

    assert result.reason == "ev_grid_projection_stale"
    assert not result.applied and result.command_sent and not result.rollback_succeeded
    assert (result.safe_state_confirmed is True) is stop_confirmed
    services = [service for _, service, _ in hass.services.calls]
    assert services == ["set_value", "turn_off"] + ([] if stop_confirmed else ["turn_off"])


def test_vehicle_refusal_between_preflight_and_dispatch_issues_no_command():
    hass = FakeHass({"switch.charger": "off", "sensor.status": "SUSPENDED_EVSE"})
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status"})
    original = adapter._vehicle_suspended
    first_check = True
    def refuse_after_preflight():
        nonlocal first_check
        observed = original()
        if first_check:
            first_check = False
            hass.states.values["sensor.status"] = "SUSPENDED_EV"
        return observed
    adapter._vehicle_suspended = refuse_after_preflight
    result = asyncio.run(adapter.async_set_charging(True))
    assert result.reason == "ev_vehicle_suspended"
    assert not result.applied and not result.command_sent
    assert hass.services.calls == []



def test_power_limit_service_failure_retains_refusal_seen_before_compensation():
    hass = FakeHass({"switch.charger": "on", "sensor.status": "SUSPENDED_EVSE",
                     "number.limit": FakeState("6", {"unit_of_measurement": "kW", "min": 1, "max": 6, "step": 1},
                                               entity_id="number.limit")})
    original = hass.services.async_call
    async def fail_limit(domain, service, data, **kwargs):
        if domain == "number":
            hass.services.calls.append((domain, service, data))
            hass.states.values["sensor.status"] = "SuspendedEV"
            raise RuntimeError("number write failed")
        await original(domain, service, data, **kwargs)
        if service == "turn_off":
            hass.states.values["sensor.status"] = "SUSPENDED_EVSE"
    hass.services.async_call = fail_limit
    adapter = EVChargerAdapter(hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "sensor.status",
                                     "ev_power_limit_entity": "number.limit"}, confirmation_timeout_seconds=0,
                               power_options={"ev_limit_min": 1, "ev_limit_max": 6})
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {
        "power_limit": {"entity_id": "number.limit", "value": 3, "unit": "kW", "physical_power_kw": 3}})))
    assert result.reason == "ev_power_limit_unconfirmed" and not result.applied
    assert result.post_state.get("vehicle_refusal_feedback") == "SuspendedEV"
    assert result.post_state.get("vehicle_refusal_at")
    assert [call[1] for call in hass.services.calls] == ["set_value", "turn_off"]


def test_pending_enphase_start_waits_for_feedback_and_respects_disconnect(monkeypatch):
    async def run():
        values = {"binary_sensor.active": "off", "sensor.update": "pending", "binary_sensor.plug": "on"}
        adapter = EVChargerAdapter(FakeHass(values), {CONF_EV_CONNECTED: "binary_sensor.plug"},
                                   confirmation_timeout_seconds=0)
        adapter.start_status_entity = "sensor.update"

        async def receipt(_delay):
            values["binary_sensor.active"] = "on"

        monkeypatch.setattr(asyncio, "sleep", receipt)
        assert await adapter._async_confirm_state("binary_sensor.active", True) == "confirmed"
        values.update({"binary_sensor.active": "off", "sensor.update": "idle"})
        assert await adapter._async_confirm_state("binary_sensor.active", True) == "timeout"
        adapter._start_limit = {"entity_id": "number.amps", "value": 7}
        assert await adapter._async_confirm_state("binary_sensor.active", True) == "unavailable"
        adapter._start_limit = None
        values["binary_sensor.plug"] = "off"
        assert await adapter._async_confirm_state("binary_sensor.active", True) == "unavailable"

    asyncio.run(run())


@pytest.mark.parametrize(("manual", "timeout"), [(False, None), (False, 60), (True, None)])
def test_pending_enphase_number_waits_for_delayed_receipt(monkeypatch, manual, timeout, pending_enphase_start):
    from homeassistant.core import Context

    reports, meta = pending_enphase_start
    rows = iter(reports)
    values = {"number.amps": FakeState("32", meta), "switch.charger": "off"}
    adapter = EVChargerAdapter(FakeHass(values), {CONF_EV_CHARGING: "binary_sensor.charging"},
                               confirmation_timeout_seconds=0)
    adapter.start_status_entity = "sensor.update"
    calls = []

    def advance():
        row = next(rows)
        values["number.amps"] = FakeState(row["amps"], {**meta, **row["attributes"]})
        values["sensor.update"] = row["status"]
        values["binary_sensor.charging"] = row["charging"]

    async def call(domain, service, data, **kwargs):
        calls.append(service)
        advance()
        if manual:
            values["number.amps"] = FakeState("12", meta)

    async def tick(delay):
        advance()

    monkeypatch.setattr(asyncio, "sleep", tick)
    adapter.hass.services.async_call = call
    confirmed = asyncio.run(adapter._async_write_number("number.amps", 7, context=Context(), timeout_seconds=timeout))
    if manual:
        assert confirmed is False
        return
    assert confirmed and values["sensor.update"] == "idle"
    assert asyncio.run(adapter._async_control_with_confirmation("switch.charger", enabled=True)).applied
    assert calls == ["set_value", "turn_on"]


def test_existing_pending_update_defers_new_start():
    adapter = EVChargerAdapter(FakeHass({"sensor.update": "pending"}), {})
    adapter.start_status_entity = "sensor.update"
    result = asyncio.run(adapter.async_execute(_action(ActionKind.EV_START, {"power_limit": {"value": 7}})))
    assert result.reason == "ev_charger_update_pending"
    assert not result.applied and not result.command_sent
    assert not adapter.hass.services.calls


@pytest.mark.parametrize(("seconds", "reason"), [(90, "ev_charging_confirmation_timeout"),
                                                (23, "ev_allocation_expired")])
def test_pending_start_deadline_is_bounded(monkeypatch, seconds, reason):
    async def run():
        start = datetime(2026, 1, 1, tzinfo=UTC)
        elapsed = 0.0
        hass = FakeHass({"switch.charger": "off", "binary_sensor.charging": "off", "sensor.update": "pending"})
        adapter = EVChargerAdapter(
            hass, {CONF_EV_CHARGER: "switch.charger", CONF_EV_CHARGING: "binary_sensor.charging"},
            confirmation_timeout_seconds=5, confirmation_poll_seconds=2,
        )
        adapter.start_status_entity = "sensor.update"

        async def tick(delay):
            nonlocal elapsed
            assert delay > 0
            elapsed += delay
            assert elapsed <= seconds

        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: elapsed)
        monkeypatch.setattr(asyncio, "sleep", tick)
        monkeypatch.setattr(ev_adapter_module.dt_util, "utcnow", lambda: start + timedelta(seconds=elapsed))
        result = await adapter._async_control_with_confirmation(
            "switch.charger", enabled=True, valid_until=start + timedelta(seconds=23 if seconds == 23 else 120),
        )
        assert not result.applied and result.reason == reason
        assert elapsed == seconds
        assert [call[1] for call in hass.services.calls] == ["turn_on", "turn_off"]

    asyncio.run(run())
