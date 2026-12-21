"""Tests for Daikin HVAC adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import Context, CoreState
from homeassistant.helpers import entity_registry

from custom_components.ha_energy_planner import hvac_adapter as hvac_adapter_module
from custom_components.ha_energy_planner.const import (
    CONF_CLIMATE_AUTOMATIONS,
    CONF_CLIMATE_CHANGE_FROM_SCHEDULER,
    CONF_CLIMATE_SCHEDULER_GUARD_TIMER,
    CONF_CLIMATE_ZONES,
    CONF_DAIKIN_CLIMATE,
    CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY,
    HVAC_DRY_ZONE_TARGETS_ABSENT,
    HVAC_PENDING_AUTOMATION_OFF,
)
from custom_components.ha_energy_planner.coordinator import (
    _is_planner_owned_control_feedback,
    _pending_zone_hvac_manual_change_entity_id,
)
from custom_components.ha_energy_planner.hvac_adapter import DaikinHVACAdapter
from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction


@dataclass(slots=True)
class FakeState:
    """Minimal HA state."""

    state: str
    attributes: dict[str, Any] = field(default_factory=dict)


class FakeStates:
    """Minimal HA state registry."""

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
        self.contexts: list[Any] = []
        self.fail_services: set[tuple[str, str]] = set()
        self.noop_entities: set[str] = set()

    async def async_call(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
        context: Any = None,
    ) -> None:
        self.calls.append((domain, service, data))
        self.contexts.append(context)
        if (domain, service) in self.fail_services:
            raise RuntimeError("service failed")
        entity_id = data["entity_id"]
        if entity_id in self.noop_entities:
            return
        if service == "turn_on":
            self.states.values[entity_id] = "on"
        elif service == "turn_off":
            self.states.values[entity_id] = "off"
        elif service == "start" and domain == "timer":
            self.states.values[entity_id] = FakeState("active", {
                "finishes_at": (hvac_adapter_module.dt_util.utcnow() + timedelta(seconds=data["duration"])).isoformat(),
            })
        elif service == "cancel" and domain == "timer":
            self.states.values[entity_id] = "idle"
        elif service == "set_hvac_mode":
            current = self.states.get(entity_id)
            self.states.values[entity_id] = FakeState(
                str(data["hvac_mode"]),
                {} if current is None else dict(current.attributes),
            )
        elif service == "set_temperature":
            current = self.states.get(entity_id)
            attributes = {} if current is None else dict(current.attributes)
            for key in ("temperature", "target_temp_low", "target_temp_high"):
                if key in data:
                    attributes[key] = data[key]
            self.states.values[entity_id] = FakeState(
                "unknown" if current is None else current.state,
                attributes,
            )


class FakeHass:
    """Minimal HA object."""

    def __init__(self, values: dict[str, str | FakeState]) -> None:
        self.states = FakeStates(values)
        self.services = FakeServices(self.states)


def _action(desired_state: dict[str, Any]) -> PlanAction:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    return PlanAction(
        action_id="hvac",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state=desired_state,
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )


def test_hvac_action_disables_automation_then_controls_climate() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 19}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    assert adapter.takeover_snapshot() == ({"automation.climate": "on"}, {})
    assert adapter.main_takeover_snapshot() == {
        "hvac_mode": "heat",
        "target_temperature": 19,
    }
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 20})))
    assert result.applied is True
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 20}),
    ]


def test_hvac_action_arms_scheduler_classifier_guard_before_actuators() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 19}),
            "automation.climate": "on",
            "input_boolean.scheduler_change": "off",
            "timer.scheduler_guard": "idle",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 20})))

    assert result.applied is True
    assert hass.services.calls == [
        (
            "timer",
            "start",
            {"entity_id": "timer.scheduler_guard", "duration": 191},
        ),
        ("input_boolean", "turn_on", {"entity_id": "input_boolean.scheduler_change"}),
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 20}),
    ]


@pytest.mark.parametrize(
    ("dry_during", "restore_automation", "suppression_only", "action_requests_sync"),
    [
        ("timer", True, False, False),
        ("input_boolean", True, False, False),
        ("automation", True, False, False),
        ("automation", False, False, False),
        ("automation", True, True, False),
        ("timer", True, False, True),
    ],
)
def test_takeover_rechecks_dry_during_scheduler_preparation(
    monkeypatch: pytest.MonkeyPatch, dry_during: str, restore_automation: bool, suppression_only: bool,
    action_requests_sync: bool,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        "automation.climate": "on",
        "input_boolean.scheduler_change": "off",
        "timer.scheduler_guard": "idle",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head,
        CONF_CLIMATE_ZONES: [zone],
        CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
    })
    if not action_requests_sync:
        adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    if not restore_automation:
        hass.services.fail_services.add(("automation", "turn_on"))
    original_call = hass.services.async_call
    trigger_service = {"timer": "start", "input_boolean": "turn_on", "automation": "turn_off"}[dry_during]

    async def call_with_dry_feedback(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        await original_call(domain, service, data, **kwargs)
        if (domain, service) == (dry_during, trigger_service):
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    monkeypatch.setattr(hass.services, "async_call", call_with_dry_feedback)
    desired = {"suppress_automations": True} if suppression_only else {"hvac_mode": "off"}
    if action_requests_sync:
        desired["configured_zones_only"] = True
    result = asyncio.run(adapter.async_execute(_action(desired)))

    expected_reason = HVAC_DRY_ZONE_TARGETS_ABSENT if restore_automation else "hvac_acquisition_rollback_failed"
    assert result.reason == expected_reason
    assert not result.applied
    assert result.command_sent is (dry_during == "automation")
    assert result.rollback_succeeded is restore_automation
    assert hass.states.get(head).state == "dry"
    assert hass.states.get("automation.climate").state == ("on" if restore_automation else "off")
    assert result.saved_automation_states == ({} if restore_automation else {"automation.climate": "on"})
    expected_calls = [("timer", "start"), ("input_boolean", "turn_on")]
    if dry_during == "automation":
        expected_calls.extend([("automation", "turn_off"), ("automation", "turn_on")])
    assert [(domain, service) for domain, service, _ in hass.services.calls] == expected_calls


@pytest.mark.parametrize("manual_override,failure", [
    (False, None), (True, None), (False, "retirement"), (True, "retirement"),
    (False, "preparation"), (False, "preparation_then_dry"), (True, "recovers_during_retirement"),
    (False, "retirement_without_dry"),
])
def test_dry_feedback_after_head_write_blocks_the_pending_zone_target(
    monkeypatch: pytest.MonkeyPatch, manual_override: bool, failure: str | None,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    automation = "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 22}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    observations: list[bool] = []
    adapter.set_dry_takeover_observation_callback(observations.append)
    dry_started = False
    save_failed = False
    retirement_failed = False
    if manual_override:
        adapter.set_manual_override_check(lambda: dry_started)
        adapter.set_zone_manual_override_check(lambda: {zone} if dry_started else set())

    async def persist_confirmation(record: dict[str, Any] | None) -> dict[str, Any] | None:
        nonlocal dry_started, save_failed, retirement_failed
        if record is not None and record["entity_id"] == zone and not dry_started:
            assert hass.states.get(head).attributes["temperature"] == 20
            if failure in {"preparation_then_dry", "retirement_without_dry"} and not save_failed:
                save_failed = True
                raise OSError("confirmation preparation failed")
            dry_started = True
            hass.states.values[head] = FakeState("dry", {"temperature": 20})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            if failure == "preparation":
                save_failed = True
                raise OSError("confirmation preparation failed")
        if record is None and dry_started and failure == "retirement" and not save_failed:
            save_failed = True
            raise OSError("confirmation retirement failed")
        if record is None and save_failed and failure == "retirement_without_dry" and not retirement_failed:
            retirement_failed = True
            raise OSError("confirmation retirement failed")
        if record is None and save_failed and failure == "preparation_then_dry" and not dry_started:
            dry_started = True
            hass.states.values[head] = FakeState("dry", {"temperature": 20})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        if record is None and dry_started and failure == "recovers_during_retirement":
            hass.states.values[head] = FakeState("cool", {"temperature": 20})
            hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 22})
        return record

    dispatch = hass.services.async_call

    async def apply_service(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        if service == "set_hvac_mode" and data["entity_id"] == head and data["hvac_mode"] == "cool":
            # Restoring the mode exposes its remembered zone target again.
            hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 22})
        await dispatch(domain, service, data, **kwargs)

    monkeypatch.setattr(hass.services, "async_call", apply_service)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter.set_confirmation_persistence_callback(persist_confirmation, None)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True,
    })))

    dry_expected = failure != "retirement_without_dry"
    assert dry_started is dry_expected
    assert ("climate", "set_temperature", {"entity_id": zone, "temperature": 20}) not in hass.services.calls
    assert (True in observations) is dry_expected
    assert not result.applied
    assert result.capability_issues == ((HVAC_DRY_ZONE_TARGETS_ABSENT,) if dry_expected else ())
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert save_failed is (failure not in {None, "recovers_during_retirement"})
    assert retirement_failed is (failure == "retirement_without_dry")
    assert result.reason == {
        "retirement": "hvac_confirmation_retirement_failed", "preparation": "hvac_control_service_failed",
        "preparation_then_dry": "hvac_control_service_failed",
        "retirement_without_dry": "hvac_control_service_failed",
    }.get(failure, "manual_hvac_override_detected" if manual_override else HVAC_DRY_ZONE_TARGETS_ABSENT)
    if manual_override:
        mode = "cool" if failure == "recovers_during_retirement" else "dry"
        assert hass.states.get(head).state == hass.states.get(zone).state == mode
    else:
        assert hass.states.get(head).attributes["temperature"] == 21
        assert hass.states.get(zone).attributes["temperature"] == 22
    assert hass.states.get(automation).state == "on"


@pytest.mark.parametrize("stage", [
    "service_failure", "missing_readback", "after_final_readback", "transient_readback", "pending_readback",
    "assumed_zone_and_dry",
])
def test_dry_during_final_confirmation_preserves_outcome_and_restores(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    head, first_zone, last_zone = "climate.daikin", "climate.first", "climate.last"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        first_zone: FakeState("cool", {"zone_id": 0, "temperature": 22}),
        last_zone: FakeState("cool", {"zone_id": 1, "temperature": 22}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, first_zone, last_zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [first_zone, last_zone]})
    observations: list[bool] = []
    adapter.set_dry_takeover_observation_callback(observations.append)

    def publish_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 20})
        if stage == "assumed_zone_and_dry":
            hass.states.values[first_zone] = FakeState("dry", {"zone_id": 0})
            hass.states.values[last_zone] = FakeState("dry", {"zone_id": 1, "assumed_state": True})
        else:
            hass.states.values[first_zone] = FakeState("dry", {"zone_id": 0, "temperature": "malformed"})
            hass.states.values[last_zone] = FakeState("dry", {"zone_id": 1})

    dispatch = hass.services.async_call
    read_state = adapter._state
    recovery_queued = False
    command_sequence: list[str] = []

    def recover_cool() -> None:
        for entity_id in (head, first_zone, last_zone):
            hass.states.values[entity_id] = FakeState("cool", {"temperature": 20})

    def sample_state(entity_id: str | None) -> FakeState | None:
        nonlocal recovery_queued
        observed = read_state(entity_id)
        if entity_id == last_zone and observed is not None and observed.state == "dry" and not recovery_queued:
            recovery_queued = True
            asyncio.get_running_loop().call_soon(recover_cool)
        return observed

    async def apply_service(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        if stage == "pending_readback" and service == "set_temperature" and data["temperature"] != 20:
            command_sequence.append("restore")
        await dispatch(domain, service, data, **kwargs)
        if (stage != "after_final_readback" and service == "set_temperature"
                and data["entity_id"] == last_zone and data["temperature"] == 20):
            publish_dry()
            if stage == "service_failure":
                raise OSError("service failed after dispatch")
        if service == "set_hvac_mode" and data["entity_id"] == head and data["hvac_mode"] == "cool":
            hass.states.values[first_zone] = FakeState("cool", {"zone_id": 0, "temperature": 20})
            hass.states.values[last_zone] = FakeState("cool", {"zone_id": 1, "temperature": 20})

    confirm = adapter._async_confirm_complete_hvac_state

    async def confirm_with_late_feedback(entity_id: str, desired: dict[str, Any]) -> bool:
        confirmed = await confirm(entity_id, desired)
        assert confirmed
        publish_dry()
        return confirmed

    async def publish_pending_readback(entity_id: str) -> None:
        assert entity_id == last_zone
        command_sequence.append("acknowledge takeover")
        recover_cool()

    if stage == "after_final_readback":
        monkeypatch.setattr(adapter, "_async_confirm_complete_hvac_state", confirm_with_late_feedback)
    if stage == "transient_readback":
        monkeypatch.setattr(adapter, "_state", sample_state)
    if stage == "pending_readback":
        monkeypatch.setattr(adapter, "_async_refresh_climate", publish_pending_readback)
    monkeypatch.setattr(hass.services, "async_call", apply_service)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    lease_seconds = int(stage in {"transient_readback", "pending_readback"})
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", lease_seconds)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True,
    })))

    assert not result.applied
    issue = "climate_zone_unavailable" if stage == "assumed_zone_and_dry" else "climate_zone_target_unavailable"
    assert result.capability_issues == (issue, HVAC_DRY_ZONE_TARGETS_ABSENT)
    assert True in observations
    if stage in {"transient_readback", "pending_readback"}:
        assert False in observations[observations.index(True) + 1:]
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert recovery_queued is (stage == "transient_readback")
    assert result.reason == {
        "service_failure": "hvac_control_service_failed",
        "missing_readback": f"climate_zone_target_unavailable,{HVAC_DRY_ZONE_TARGETS_ABSENT}",
        "after_final_readback": f"climate_zone_target_unavailable,{HVAC_DRY_ZONE_TARGETS_ABSENT}",
        "transient_readback": f"climate_zone_target_unavailable,{HVAC_DRY_ZONE_TARGETS_ABSENT}",
        "pending_readback": f"climate_zone_target_unavailable,{HVAC_DRY_ZONE_TARGETS_ABSENT}",
        "assumed_zone_and_dry": f"climate_zone_unavailable,{HVAC_DRY_ZONE_TARGETS_ABSENT}",
    }[stage]
    if stage == "pending_readback":
        assert command_sequence == ["acknowledge takeover", "restore", "restore", "restore"]
    assert hass.states.get(head).attributes["temperature"] == 21
    assert hass.states.get(first_zone).attributes["temperature"] == 22
    assert hass.states.get(last_zone).attributes["temperature"] == 22


@pytest.mark.parametrize("second_switch,dry_stage", [
    (False, "service"), (True, "service"), (True, "poll"), (True, "before_next_switch"),
    (True, "service_timeout"), (True, "dry_after_service_timeout"),
])
def test_dry_after_first_zone_switch_blocks_followup_actuators(
    monkeypatch: pytest.MonkeyPatch, second_switch: bool, dry_stage: str,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    first, second = "switch.first", "switch.second"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 22}),
        first: "off",
        second: "off",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    switches = [first, second] if second_switch else [first]
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [*switches, zone]})
    dispatch = hass.services.async_call
    commands: list[dict[str, Any]] = []
    adapter.set_command_callback(commands.append)
    read_state = adapter._state
    recovery_queued = False
    ack_pending = False
    switch_io: list[str] = []
    confirm_state = adapter._async_confirm_state

    def publish_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def confirm_and_publish_dry(entity_id: str, expected: str) -> bool:
        confirmed = await confirm_state(entity_id, expected)
        if entity_id == first and expected == "on":
            publish_dry()
        return confirmed

    def acknowledge_switch() -> None:
        nonlocal ack_pending
        ack_pending = False
        switch_io.append("acknowledge takeover")
        hass.states.values[first] = "on"
        hass.states.values[head] = FakeState("cool", {"temperature": 21})
        hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 22})

    def sample_state(entity_id: str | None) -> FakeState | None:
        nonlocal recovery_queued
        observed = read_state(entity_id)
        if entity_id == first and ack_pending and not recovery_queued:
            if dry_stage == "dry_after_service_timeout":
                publish_dry()
            recovery_queued = True
            asyncio.get_running_loop().call_soon(acknowledge_switch)
        return observed

    async def apply_service(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        nonlocal ack_pending
        await dispatch(domain, service, data, **kwargs)
        if service == "turn_on" and data["entity_id"] == first and dry_stage != "before_next_switch":
            if dry_stage != "dry_after_service_timeout":
                publish_dry()
            if dry_stage in {"poll", "service_timeout", "dry_after_service_timeout"}:
                hass.states.values[first] = "off"
                ack_pending = True
            if dry_stage in {"service_timeout", "dry_after_service_timeout"}:
                raise TimeoutError("zone service timed out after acceptance")
        elif service == "turn_off" and data["entity_id"] == first:
            switch_io.append("restore")
        elif service == "set_hvac_mode" and data["entity_id"] == head:
            # Any mode write during rollback is distinct from takeover.
            hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 22})

    monkeypatch.setattr(hass.services, "async_call", apply_service)
    delayed = dry_stage in {"poll", "service_timeout", "dry_after_service_timeout"}
    if delayed:
        monkeypatch.setattr(adapter, "_state", sample_state)
    if dry_stage == "before_next_switch":
        monkeypatch.setattr(adapter, "_async_confirm_state", confirm_and_publish_dry)
    confirmation_seconds = int(delayed)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", confirmation_seconds)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True,
    })))

    assert not any(row["stage"] == "issued" and row["entity_id"] == head and not row["restoration"] for row in commands)
    assert ("switch", "turn_on", {"entity_id": second}) not in hass.services.calls
    assert not result.applied
    if delayed:
        assert switch_io == ["acknowledge takeover", "restore"]
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT,)
    assert result.command_sent is True
    assert result.rollback_succeeded is True
    assert hass.states.get(first).state == "off"
    assert hass.states.get(head).attributes["temperature"] == 21


@pytest.mark.parametrize("scenario", ["demand", "shutdown", "already_assumed_before_shutdown"])
def test_assumed_synchronized_zone_blocks_followup_demand_and_preserves_shutdown(monkeypatch, scenario):
    head, zone, switch = "climate.daikin", "climate.zone", "switch.zone"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"temperature": 21, "zone_id": 0}),
        switch: "off",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [switch, zone]})
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dispatch = hass.services.async_call
    if scenario == "already_assumed_before_shutdown":
        hass.states.values[zone].attributes = {"assumed_state": True, "zone_id": 0}

    async def assume_zone_after_first_actuator(domain, service, data, **kwargs):
        await dispatch(domain, service, data, **kwargs)
        if (service, data["entity_id"]) in {("turn_on", switch), ("turn_off", head)}:
            hass.states.values[zone].attributes["assumed_state"] = True

    hass.services.async_call = assume_zone_after_first_actuator
    desired = {"hvac_mode": "off"}
    if scenario == "demand":
        desired.update(hvac_mode="cool", target_temperature=20, enable_zones=True, configured_zones_only=True)
    result = asyncio.run(adapter.async_execute(_action(desired)))
    assert result.command_sent
    if scenario != "demand":
        assert result.applied
        assert hass.states.get(head).state == "off"
        assert hass.services.calls == [("climate", "turn_off", {"entity_id": head})]
    else:
        assert not result.applied
        assert "climate_zone_unavailable" in result.capability_issues
        assert hass.states.get(head).attributes["temperature"] == 21
        assert all(payload.get("temperature") != 20 for _, _, payload in hass.services.calls)
    assert hass.states.get(switch).state == "off"


def test_assumed_head_during_final_zone_readback_blocks_takeover(monkeypatch):
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"temperature": 22, "zone_id": 0}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]})
    zone_confirmed = False
    loss_queued = False

    def assume_head():
        hass.states.values[head].attributes["assumed_state"] = True

    def observe_command(record):
        nonlocal zone_confirmed, loss_queued
        if record["stage"] != "confirmed":
            return
        if record["entity_id"] == zone:
            zone_confirmed = True
        elif record["entity_id"] == head and zone_confirmed and not loss_queued:
            loss_queued = True
            asyncio.get_running_loop().call_soon(assume_head)

    adapter.set_command_callback(observe_command)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True,
    })))
    assert loss_queued and not result.applied
    assert "daikin_climate_unavailable" in result.capability_issues


@pytest.mark.parametrize("feedback_loss", ["before_setpoint", "during_setpoint", "unused_zone_climate"])
def test_legacy_takeover_requires_observed_feedback_from_enabled_dampers(monkeypatch, feedback_loss):
    head, climate, opened, closed = "climate.daikin", "climate.zone", "switch.open", "switch.closed"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        climate: FakeState("cool", {"temperature": 22}),
        opened: FakeState("on"),
        closed: "off",
    })
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [opened, closed, climate],
    })
    dispatch = hass.services.async_call

    async def lose_zone_feedback(domain, service, data, **kwargs):
        await dispatch(domain, service, data, **kwargs)
        if feedback_loss == "before_setpoint" and (service, data["entity_id"]) == ("turn_on", closed):
            hass.states.values[opened].attributes["assumed_state"] = True
        if service == "set_temperature" and data.get("temperature") == 20 and feedback_loss != "before_setpoint":
            target = climate if feedback_loss == "unused_zone_climate" else opened
            hass.states.values[target].attributes["assumed_state"] = True

    hass.services.async_call = lose_zone_feedback
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": False,
    })))
    if feedback_loss == "unused_zone_climate":
        assert result.applied and result.capability_issues == ()
        assert hass.states.get(head).attributes["temperature"] == 20
    else:
        assert not result.applied and "climate_zone_unavailable" in result.capability_issues
        assert hass.states.get(head).attributes["temperature"] == 21
        assert hass.states.get(closed).state == "off"
    if feedback_loss == "before_setpoint":
        assert all(payload.get("temperature") != 20 for _, _, payload in hass.services.calls)


def test_noop_legacy_takeover_still_requires_observed_damper_at_confirmation():
    head, damper = "climate.daikin", "switch.zone"
    hass = FakeHass({head: FakeState("cool", {"temperature": 20}), damper: FakeState("on")})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [damper]})

    async def run():
        def lose_feedback():
            hass.states.values[damper].attributes["assumed_state"] = True

        asyncio.get_running_loop().call_soon(lose_feedback)
        return await adapter.async_execute(_action({
            "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True,
        }))

    result = asyncio.run(run())
    assert not result.applied and result.reason == "climate_zone_unavailable"
    assert not hass.services.calls


@pytest.mark.parametrize(
    "failure", [
        "readback_timeout", "target_unavailable", "late_service_ack", "stop_actions_timeout",
        "late_ack_with_override", "dry_during_recovery_save", "service_error_readback_timeout",
    ],
)
def test_automation_failure_records_dry_and_distinguishes_dispatch(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    initial_power = "off" if failure == "stop_actions_timeout" else "on"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: FakeState(initial_power, {"current": int(initial_power == "off")}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    original_dispatch = hvac_adapter_module.async_call_device_service
    sent = failure != "target_unavailable"
    delayed = failure in {"late_service_ack", "late_ack_with_override", "dry_during_recovery_save"}
    overridden = False
    pending_off = False
    ack_queued = False
    recoveries: list[dict[str, str]] = []
    state = adapter._state

    def publish_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def save_recovery(automations, unsent, prior_confirmation):
        recoveries.append(automations)
        if failure == "dry_during_recovery_save":
            assert hass.states.get(head).state == "cool"
            publish_dry()

    def acknowledge_off() -> None:
        nonlocal pending_off
        assert recoveries == [{automation: "on"}]
        pending_off = False
        hass.states.values[automation] = FakeState("off", {"current": 0})

    def sample_state(entity_id: str | None) -> FakeState | None:
        nonlocal ack_queued
        observed = state(entity_id)
        if entity_id == automation and pending_off and not ack_queued:
            ack_queued = True
            asyncio.get_running_loop().call_soon(acknowledge_off)
        return observed

    async def change_during_suppression(hass, domain, service, data, **kwargs):
        nonlocal pending_off, overridden
        if (domain, service) == ("automation", "turn_off") and not sent:
            hass.states.values[automation] = FakeState("unavailable", {})
        try:
            await original_dispatch(hass, domain, service, data, **kwargs)
        finally:
            if (domain, service) == ("automation", "turn_off"):
                if sent:
                    hass.states.values[automation] = FakeState(initial_power, {"current": 0})
                if failure != "dry_during_recovery_save":
                    publish_dry()
        if (delayed or failure == "stop_actions_timeout") and (domain, service) == ("automation", "turn_off"):
            pending_off = delayed
            overridden = failure == "late_ack_with_override"
            raise TimeoutError("automation suppression timed out after acceptance")
        if failure == "service_error_readback_timeout" and (domain, service) == ("automation", "turn_off"):
            raise RuntimeError("suppression response failed before feedback")

    monkeypatch.setattr(hvac_adapter_module, "async_call_device_service", change_during_suppression)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", int(delayed))
    if delayed:
        adapter.set_pre_dispatch_recovery_callback(save_recovery)
        monkeypatch.setattr(adapter, "_state", sample_state)
    adapter.set_manual_override_check(lambda: overridden)
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.reason == "hvac_automation_service_failed"
    assert result.rollback_succeeded is True
    assert result.saved_automation_states == {}
    assert result.command_sent is sent
    assert HVAC_DRY_ZONE_TARGETS_ABSENT in result.capability_issues
    assert not result.capability_refused
    assert hass.states.get(head).state == "dry"
    expected = [("automation", "turn_off")] if sent else []
    if delayed or failure in {"readback_timeout", "service_error_readback_timeout"}:
        expected.append(("automation", "turn_on"))
        assert not pending_off and hass.states.get(automation).state == "on"
    if failure == "stop_actions_timeout":
        assert hass.states.get(automation).state == "off"
    assert [(domain, service) for domain, service, _ in hass.services.calls] == expected


def test_cancelled_suppression_before_dispatch_retains_no_automation_work(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    recovery = []

    async def cancel_before_dispatch(hass, domain, service, data, **kwargs):
        assert (domain, service) == ("automation", "turn_off")
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        raise asyncio.CancelledError

    async def save_recovery(automations, unsent, prior_confirmation):
        recovery.append((automations, unsent, prior_confirmation))

    monkeypatch.setattr(hvac_adapter_module, "async_call_device_service", cancel_before_dispatch)
    adapter.set_pre_dispatch_recovery_callback(save_recovery)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert recovery == [({}, None, None)]
    assert hass.services.calls == []


@pytest.mark.parametrize("cancel_during", ["dispatch", "readback"])
def test_cancelled_dry_suppression_settles_before_automation_recovery(
    monkeypatch: pytest.MonkeyPatch, cancel_during: str,
) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    entry_data = {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation]}
    adapter = DaikinHVACAdapter(hass, entry_data)
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dispatch, read_state = hass.services.async_call, hass.states.get
    confirm = adapter._async_confirm_state
    recovery: dict[str, str] = {}
    acknowledgement_queued = False

    async def save_recovery(automations, unsent, prior_confirmation):
        assert (unsent, prior_confirmation) == (None, None)
        recovery.update(automations)

    async def apply_service(domain, service, data, **kwargs):
        await dispatch(domain, service, data, **kwargs)
        if (domain, service) == ("automation", "turn_off"):
            hass.states.values[automation] = "on"
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            if cancel_during == "dispatch":
                raise asyncio.CancelledError

    async def cancel_before_readback(entity_id, expected_state, **kwargs):
        if not recovery:
            raise asyncio.CancelledError
        return await confirm(entity_id, expected_state, **kwargs)

    def acknowledge_off() -> None:
        hass.states.values[automation] = "off"

    def sample_state(entity_id: str) -> FakeState | None:
        nonlocal acknowledgement_queued
        if entity_id == automation and recovery and not acknowledgement_queued:
            acknowledgement_queued = True
            asyncio.get_running_loop().call_soon(acknowledge_off)
        return read_state(entity_id)

    async def execute_then_restore():
        with pytest.raises(asyncio.CancelledError):
            await adapter.async_execute(_action({"suppress_automations": True}))
        assert recovery == {automation: "on"}
        reloaded = DaikinHVACAdapter(hass, entry_data)
        restored = await reloaded.async_restore(saved_automation_states=recovery)
        await asyncio.sleep(0)
        return restored

    monkeypatch.setattr(hass.services, "async_call", apply_service)
    monkeypatch.setattr(hass.states, "get", sample_state)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 1)
    if cancel_during == "readback":
        monkeypatch.setattr(adapter, "_async_confirm_state", cancel_before_readback)
    adapter.set_pre_dispatch_recovery_callback(save_recovery)
    result = asyncio.run(execute_then_restore())

    assert result.applied
    assert not result.saved_automation_states
    assert hass.states.get(automation).state == "on"
    assert [(domain, service) for domain, service, _ in hass.services.calls] == [
        ("automation", "turn_off"), ("automation", "turn_on"),
    ]


@pytest.mark.parametrize("domain", ["automation", "switch"])
def test_manual_dry_override_waits_for_accepted_helper_write(
    monkeypatch: pytest.MonkeyPatch, domain: str,
) -> None:
    head, zone, helper = "climate.daikin", "climate.zone", f"{domain}.hvac"
    baseline, requested = ("on", "off") if domain == "automation" else ("off", "on")
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        helper: baseline,
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head,
        CONF_CLIMATE_ZONES: [zone, helper] if domain == "switch" else [zone],
        CONF_CLIMATE_AUTOMATIONS: [helper] if domain == "automation" else [],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dispatch = hass.services.async_call
    sample = adapter._state
    overridden = False
    acknowledgement_queued = False
    events: list[str] = []

    def acknowledge() -> None:
        events.append("acknowledge")
        hass.states.values[helper] = requested

    def read_state(entity_id: str | None) -> FakeState | None:
        nonlocal acknowledgement_queued
        observed = sample(entity_id)
        if entity_id == helper and overridden and not acknowledgement_queued:
            acknowledgement_queued = True
            asyncio.get_running_loop().call_soon(acknowledge)
        return observed

    async def apply_service(service_domain, service, data, **kwargs):
        nonlocal overridden
        await dispatch(service_domain, service, data, **kwargs)
        if service == f"turn_{requested}":
            hass.states.values[helper] = baseline
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            overridden = True
        else:
            events.append("restore")

    async def execute():
        desired = {"suppress_automations": True} if domain == "automation" else {
            "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True,
        }
        result = await adapter.async_execute(_action(desired))
        await asyncio.sleep(0)
        return result

    adapter.set_manual_override_check(lambda: overridden)
    monkeypatch.setattr(adapter, "_state", read_state)
    monkeypatch.setattr(hass.services, "async_call", apply_service)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 1)
    result = asyncio.run(execute())

    assert events == ["acknowledge", "restore"]
    assert hass.states.get(helper).state == baseline
    expected_reason = HVAC_DRY_ZONE_TARGETS_ABSENT if domain == "automation" else "manual_hvac_override_detected"
    assert result.reason == expected_reason
    assert result.rollback_succeeded
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT,)
    assert all(service_domain == domain for service_domain, _, _ in hass.services.calls)


def test_dry_during_supersession_save_settles_failed_climate_write_before_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, zone, other = "climate.daikin", "climate.zone", "climate.other"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        other: FakeState("cool", {"zone_id": 1, "temperature": 21}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone, other), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, other]})
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dispatch = hass.services.async_call
    wait_for_climate = adapter._async_wait_for_climate
    superseded: set[str] = set()
    events: list[str] = []

    async def save_override(main: bool, zones: set[str]) -> None:
        assert not main and zones == {other}
        events.append("persist supersession")
        await asyncio.sleep(0)
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def execute():
        def acknowledge() -> None:
            events.append("acknowledge")
            hass.states.values[head] = FakeState(hass.states.get(head).state, {"temperature": 20})

        async def settle_readback(entity_id, matches):
            if entity_id == head and matches(FakeState("dry", {"temperature": 20})) and "acknowledge" not in events:
                asyncio.get_running_loop().call_soon(acknowledge)
            return await wait_for_climate(entity_id, matches)

        async def apply_service(domain, service, data, **kwargs):
            if data["entity_id"] == head:
                if service == "set_temperature" and data.get("temperature") == 20:
                    superseded.add(other)
                    raise RuntimeError("service failed after accepting the target")
                if service == "set_hvac_mode":
                    events.append("restore head")
                    hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 21})
            await dispatch(domain, service, data, **kwargs)

        monkeypatch.setattr(hass.services, "async_call", apply_service)
        monkeypatch.setattr(adapter, "_async_wait_for_climate", settle_readback)
        result = await adapter.async_execute(_action({
            "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True,
        }))
        if "acknowledge" not in events:
            acknowledge()
        return result

    adapter.set_zone_manual_override_check(lambda: superseded)
    adapter.set_manual_supersession_persistence_callback(save_override)
    result = asyncio.run(execute())

    assert events == ["persist supersession", "acknowledge", "restore head"]
    assert result.reason == "hvac_control_service_failed"
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT,)
    assert result.rollback_succeeded
    assert hass.states.get(head).attributes["temperature"] == 21


@pytest.mark.parametrize("restoration_fails", [False, True])
def test_dry_first_seen_during_post_dispatch_automation_restoration(
    monkeypatch: pytest.MonkeyPatch, restoration_fails: bool,
) -> None:
    head, zone, other, automation = "climate.daikin", "climate.zone", "climate.other", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        other: FakeState("cool", {"zone_id": 1, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone, other), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, other], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dry_observations = []
    adapter.set_dry_takeover_observation_callback(dry_observations.append)
    dispatch = hass.services.async_call

    async def apply_service(domain, service, data, **kwargs):
        if data["entity_id"] == head and service == "set_temperature" and data.get("temperature") == 20:
            raise RuntimeError("thermostat command failed")
        if (domain, service) == ("automation", "turn_on"):
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            hass.states.values[other] = FakeState("dry", {"zone_id": 1, "temperature": "NaN"})
            if restoration_fails:
                raise RuntimeError("automation restoration failed")
        await dispatch(domain, service, data, **kwargs)

    monkeypatch.setattr(hass.services, "async_call", apply_service)
    action = _action({"hvac_mode": "cool", "target_temperature": 20, "enable_zones": True})
    result = asyncio.run(adapter.async_execute(action))

    assert result.reason == ("hvac_acquisition_rollback_failed" if restoration_fails else "hvac_control_service_failed")
    assert result.rollback_succeeded is not restoration_fails
    assert set(result.capability_issues) == {HVAC_DRY_ZONE_TARGETS_ABSENT, "climate_zone_target_unavailable"}
    assert dry_observations[-1] is True


def test_pre_dispatch_manual_override_records_dry_during_automation_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dispatch = hass.services.async_call
    overridden = False

    async def apply_service(domain, service, data, **kwargs):
        nonlocal overridden
        await dispatch(domain, service, data, **kwargs)
        if (domain, service) == ("automation", "turn_off"):
            overridden = True
        if (domain, service) == ("automation", "turn_on"):
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    adapter.set_manual_override_check(lambda: overridden)
    monkeypatch.setattr(hass.services, "async_call", apply_service)
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT,)
    assert result.rollback_succeeded and result.command_sent
    assert hass.states.get(automation).state == "on"
    assert [domain for domain, _, _ in hass.services.calls] == ["automation", "automation"]


def test_post_dispatch_recovery_records_missing_target_after_dry_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: "on",
    })
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    observations: list[bool] = []
    adapter.set_dry_takeover_observation_callback(observations.append)
    dispatch = hass.services.async_call

    async def apply_service(domain, service, data, **kwargs):
        await dispatch(domain, service, data, **kwargs)
        if service == "set_temperature" and data["entity_id"] == head and data["temperature"] == 20:
            hass.states.values[head] = FakeState("dry", {"temperature": 20})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            raise RuntimeError("thermostat command failed after dispatch")
        if service == "set_hvac_mode" and data["entity_id"] == head:
            hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 21})
        if (domain, service) == ("automation", "turn_on"):
            assert hass.states.get(head).state == "cool"
            hass.states.values[zone] = FakeState("cool", {"zone_id": 0})

    monkeypatch.setattr(hass.services, "async_call", apply_service)
    action = _action({"hvac_mode": "cool", "target_temperature": 20, "enable_zones": True})
    result = asyncio.run(adapter.async_execute(action))

    assert result.reason == "hvac_control_service_failed"
    assert result.rollback_succeeded
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT, "climate_zone_target_unavailable")
    assert True in observations and observations[-1] is False


@pytest.mark.parametrize("suppression_fails", [False, True])
@pytest.mark.parametrize("dry_ends_during_recovery", [False, True])
def test_dry_refusal_rechecks_other_zones_after_automation_recovery(
    monkeypatch: pytest.MonkeyPatch, suppression_fails: bool, dry_ends_during_recovery: bool,
) -> None:
    head, zone, other_zone, automation = "climate.daikin", "climate.zone", "climate.other", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        other_zone: FakeState("cool", {"zone_id": 1, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone, other_zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, other_zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dry_observations: list[bool] = []
    adapter.set_dry_takeover_observation_callback(dry_observations.append)
    original = hass.services.async_call

    async def dispatch(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if (domain, service) == ("automation", "turn_off"):
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
            if suppression_fails:
                raise OSError("suppression handler failed")
        if (domain, service) == ("automation", "turn_on"):
            mode = "cool" if dry_ends_during_recovery else "dry"
            if dry_ends_during_recovery:
                hass.states.values[head] = FakeState("cool", {"temperature": 21})
                hass.states.values[zone] = FakeState("cool", {"zone_id": 0, "temperature": 21})
            hass.states.values[other_zone] = FakeState(mode, {"zone_id": 1, "temperature": "NaN"})

    monkeypatch.setattr(hass.services, "async_call", dispatch)
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert set(result.capability_issues) == {HVAC_DRY_ZONE_TARGETS_ABSENT, "climate_zone_target_unavailable"}
    assert result.rollback_succeeded is True
    assert result.command_sent is True
    assert True in dry_observations
    assert dry_observations[-1] is not dry_ends_during_recovery
    assert [(domain, service) for domain, service, _ in hass.services.calls] == [
        ("automation", "turn_off"), ("automation", "turn_on"),
    ]


@pytest.mark.parametrize("actuator", ["climate", "switch"])
@pytest.mark.parametrize("enter_dry", [False, True])
def test_first_actuator_local_refusal_retires_untouched_hvac_baselines(
    monkeypatch: pytest.MonkeyPatch, actuator: str, enter_dry: bool,
) -> None:
    head, zone, switch = "climate.daikin", "climate.bedroom", "switch.zone"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        switch: "off" if actuator == "switch" else "on",
        "input_boolean.scheduler_change": "off",
        "timer.scheduler_guard": "idle",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, switch],
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    original_preflight = hvac_adapter_module.async_call_device_service
    recovery = []

    async def save_recovery(automations, unsent, prior_confirmation):
        assert prior_confirmation is None
        recovery.append((automations, unsent))

    def set_dry():
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def preflight(hass, domain, service, data, **kwargs):
        # Inject the loss at the last local preflight, after adapter discovery.
        if domain == actuator:
            hass.states.values[data["entity_id"]] = "unavailable"
        try:
            await original_preflight(hass, domain, service, data, **kwargs)
        except hvac_adapter_module.DeviceTargetUnavailable:
            if enter_dry:
                asyncio.get_running_loop().call_soon(set_dry)
            raise

    monkeypatch.setattr(hvac_adapter_module, "async_call_device_service", preflight)
    adapter.set_pre_dispatch_recovery_callback(save_recovery)
    action = _action({"hvac_mode": "cool", "target_temperature": 20, "enable_zones": True})
    result = asyncio.run(adapter.async_execute(action))

    assert result.reason == ("hvac_control_service_failed" if actuator == "climate" else "hvac_zone_service_failed")
    assert result.rollback_succeeded is True
    assert result.command_sent is False
    expected_issues = []
    if actuator == "switch":
        expected_issues.append("climate_zone_unavailable")
    elif not enter_dry:
        expected_issues.append("daikin_climate_unavailable")
    if enter_dry:
        expected_issues.append(HVAC_DRY_ZONE_TARGETS_ABSENT)
    assert result.capability_issues == tuple(expected_issues)
    assert [(domain, service) for domain, service, _ in hass.services.calls] == [
        ("timer", "start"), ("input_boolean", "turn_on"),
    ]
    (automations, unsent), = recovery
    assert automations == {}
    if actuator == "climate":
        assert unsent["entity_id"] == head
        assert adapter._recovery_confirmation is None
    else:
        assert unsent is None


@pytest.mark.parametrize("boundary", ["supersession", "supersession_error", "reconciliation"])
def test_manual_zone_override_does_not_restore_an_untouched_head_in_dry(
    monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    head, zone, automation = "climate.daikin", "climate.bedroom", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: FakeState("on", {"current": 0}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    superseded: set[str] = set()
    adapter.set_zone_manual_override_check(lambda: superseded)
    original = hass.services.async_call

    def enter_dry() -> None:
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def dispatch(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if (domain, service) == ("automation", "turn_off"):
            superseded.add(zone)

    async def persist_supersession(entity_ids: set[str]) -> None:
        assert entity_ids == {zone}
        if boundary != "reconciliation":
            enter_dry()
        if boundary == "supersession_error":
            raise OSError("supersession write failed")

    async def reconcile() -> None:
        enter_dry()

    pending_recovery = []

    async def persist_dry_recovery(automations, unsent, prior_confirmation):
        assert prior_confirmation is None
        pending_recovery.append((automations, unsent))

    monkeypatch.setattr(hass.services, "async_call", dispatch)
    if boundary == "reconciliation":
        monkeypatch.setattr(adapter, "_async_reconcile_recovery", reconcile)
    adapter.set_zone_manual_override_persistence_callback(persist_supersession)
    adapter.set_pre_dispatch_recovery_callback(persist_dry_recovery)
    action = _action({"hvac_mode": "cool", "target_temperature": 20, "enable_zones": True})

    if boundary == "supersession_error":
        with pytest.raises(OSError, match="supersession write failed"):
            asyncio.run(adapter.async_execute(action))
        assert [(domain, service) for domain, service, _ in hass.services.calls] == [("automation", "turn_off")]
    else:
        result = asyncio.run(adapter.async_execute(action))
        assert result.reason == HVAC_DRY_ZONE_TARGETS_ABSENT
        assert result.command_sent is True
        assert result.rollback_succeeded is True
        assert [(domain, service) for domain, service, _ in hass.services.calls] == [
            ("automation", "turn_off"), ("automation", "turn_on"),
        ]
    assert pending_recovery == [({automation: "on"}, None)]
    assert hass.states.get(head).state == "dry"


@pytest.mark.parametrize(("retirement_fails", "intent_cancelled", "recovery_save_fails"), [
    (False, False, False), (True, False, False), (True, True, False), (True, True, True),
])
def test_dry_entered_while_retiring_an_unsent_confirmation_blocks_hvac_rollback(
    monkeypatch: pytest.MonkeyPatch, retirement_fails: bool, intent_cancelled: bool, recovery_save_fails: bool,
) -> None:
    head, zone, automation = "climate.daikin", "climate.bedroom", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: FakeState("on", {"current": 0}),
    })
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    saved_recovery = []
    cancellation = asyncio.CancelledError()
    retirement_error = OSError("could not retire the command intent")
    save_error = OSError("could not save narrowed recovery")

    async def save_confirmation(record):
        if record is not None:
            if intent_cancelled:
                raise cancellation
            raise OSError("could not save the command intent")
        await asyncio.sleep(0)
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        if retirement_fails:
            raise retirement_error

    async def save_recovery(automations, unsent, prior_confirmation):
        assert prior_confirmation is None
        saved_recovery.append((automations, unsent))
        if recovery_save_fails:
            raise save_error

    adapter.set_confirmation_persistence_callback(save_confirmation)
    adapter.set_pre_dispatch_recovery_callback(save_recovery)
    action = _action({"hvac_mode": "cool", "target_temperature": 22})
    expected_calls = [("automation", "turn_off")]
    if intent_cancelled:
        with pytest.raises(asyncio.CancelledError) as caught:
            asyncio.run(adapter.async_execute(action))
        assert caught.value is cancellation
        assert caught.value.__cause__ is (save_error if recovery_save_fails else retirement_error)
    else:
        result = asyncio.run(adapter.async_execute(action))
        assert result.reason == HVAC_DRY_ZONE_TARGETS_ABSENT
        assert result.rollback_succeeded is True
        expected_calls.append(("automation", "turn_on"))

    assert [(domain, service) for domain, service, _ in hass.services.calls] == expected_calls
    (automations, unsent), = saved_recovery
    assert automations == {automation: "on"}
    assert unsent["entity_id"] == head
    assert hass.states.get(head).state == "dry"


def test_fatal_interruption_retires_the_unsent_confirmation() -> None:
    head = "climate.daikin"
    hass = FakeHass({head: FakeState("cool", {"temperature": 21})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head})
    interruption = BaseException("stop")
    saved = []

    async def persist(record):
        saved.append(record)
        if record is not None:
            raise interruption

    adapter.set_confirmation_persistence_callback(persist)
    with pytest.raises(BaseException) as caught:
        asyncio.run(adapter._async_command(hass, "climate", "set_temperature", {"entity_id": head, "temperature": 22}))

    assert caught.value is interruption
    pending, retired = saved
    assert pending["entity_id"] == head
    assert retired is None
    assert hass.services.calls == []


@pytest.mark.parametrize("restore_fails", [False, True])
def test_cancelled_cool_intent_survives_failed_cleanup(restore_fails: bool) -> None:
    head = "climate.daikin"
    hass = FakeHass({head: FakeState("cool", {"temperature": 21})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head})
    interruption = asyncio.CancelledError()
    retirement_error = OSError("could not retire the Cool command intent")
    restore_error = OSError("could not restore after cancellation")
    saved = []

    async def persist(record):
        saved.append(record)
        if record is not None:
            raise interruption
        raise retirement_error

    async def restore(**_kwargs):
        raise restore_error

    adapter.set_confirmation_persistence_callback(persist)
    if restore_fails:
        adapter.async_restore = restore
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 22})))

    assert caught.value is interruption
    assert caught.value.__cause__ is (restore_error if restore_fails else retirement_error)
    pending, retired = saved
    assert pending["entity_id"] == head
    assert retired is None
    assert hass.services.calls == []


@pytest.mark.parametrize(("baseline", "verified", "recovery_save_fails"), [
    ("off", True, False), ("cool", True, False), ("off", False, False), ("cool", True, True),
])
def test_cancelled_takeover_recovers_only_dispatched_work_in_verified_dry(
    monkeypatch: pytest.MonkeyPatch, baseline: str, verified: bool, recovery_save_fails: bool,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({
        head: FakeState(baseline, {"temperature": 21}),
        zone: FakeState(baseline, {"zone_id": 0, "temperature": 21}),
        "input_boolean.scheduler_change": "off",
        "timer.scheduler_guard": "idle",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone) if verified else (head,), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head,
        CONF_CLIMATE_ZONES: [zone],
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    dry_observations: list[bool] = []
    adapter.set_dry_takeover_observation_callback(dry_observations.append)
    original = hass.services.async_call
    guard_calls = 0
    save_error = OSError("could not save narrowed recovery")

    async def fail_save(automations, unsent, prior_confirmation):
        assert (automations, unsent, prior_confirmation) == ({}, None, None)
        raise save_error

    if recovery_save_fails:
        adapter.set_pre_dispatch_recovery_callback(fail_save)

    async def dispatch(domain, service, data, **kwargs):
        nonlocal guard_calls
        if (domain, service) == ("timer", "start"):
            guard_calls += 1
            if guard_calls == 1:
                hass.states.values[head] = FakeState("dry", {"temperature": 21})
                hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
                raise asyncio.CancelledError
            raise TimeoutError
        await original(domain, service, data, **kwargs)

    monkeypatch.setattr(hass.services, "async_call", dispatch)
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 20})))
    assert caught.value.__cause__ is (save_error if recovery_save_fails else None)

    if verified:
        assert hass.states.get(head).state == "dry"
        assert guard_calls == 1
        assert hass.services.calls == []
        assert dry_observations == [True]
    else:
        assert hass.services.calls == [("climate", "turn_off", {"entity_id": head})]
        assert hass.states.get(head).state == "off"
        assert dry_observations == [False]


@pytest.mark.parametrize("transition", ["before_readback", "during_retirement", "failed_retirement"])
def test_dry_during_confirmation_of_matching_setpoints_cannot_trigger_rollback(
    monkeypatch: pytest.MonkeyPatch, transition: str,
) -> None:
    head, zone = "climate.daikin", "climate.zone"
    states = {
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
    }
    if transition == "during_retirement":
        states = {head: FakeState("off", {"temperature": 21}), zone: FakeState("off", {"zone_id": 0})}
    hass = FakeHass(states)
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]})
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    original_wait = adapter._async_wait_for_climate
    entered_dry = False

    def enter_dry() -> None:
        nonlocal entered_dry
        entered_dry = True
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def wait_for_feedback(entity_id, matches):
        if not entered_dry:
            enter_dry()
        return await original_wait(entity_id, matches)

    async def retire_confirmation(record):
        assert record is None
        await asyncio.sleep(0)
        enter_dry()
        if transition == "failed_retirement":
            raise OSError("confirmation retirement failed after Dry feedback")

    if transition != "before_readback":
        adapter.set_confirmation_persistence_callback(retire_confirmation, {"entity_id": head})
        desired = {"hvac_mode": "off" if transition == "during_retirement" else "cool"}
    else:
        monkeypatch.setattr(adapter, "_async_wait_for_climate", wait_for_feedback)
        desired = {"hvac_mode": "cool", "target_temperature": 21, "enable_zones": True, "configured_zones_only": True}
    result = asyncio.run(adapter.async_execute(_action(desired)))

    assert result.reason == HVAC_DRY_ZONE_TARGETS_ABSENT
    assert result.capability_refused
    assert not result.command_sent
    assert hass.states.get(head).state == "dry"
    assert not hass.services.calls


@pytest.mark.parametrize(("boundary", "expected_reason"), [
    ("initial", "climate_scheduler_guard_failed"),
    ("zone", "hvac_zone_service_failed"),
    ("head", "hvac_state_confirmation_failed"),
])
@pytest.mark.parametrize("action_requests_sync", [False, True])
def test_failed_guard_retires_untouched_baseline_when_dry_follows(
    monkeypatch: pytest.MonkeyPatch, boundary: str, expected_reason: str, action_requests_sync: bool,
) -> None:
    head, zone, switch, automation = "climate.daikin", "climate.zone", "switch.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        switch: "off" if boundary == "zone" else "on",
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone, switch], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    if not action_requests_sync:
        adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    guard_calls = 0
    recovery = []

    def enter_dry():
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    async def arm_guard(**_kwargs):
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == (1 if boundary == "initial" else 3):
            asyncio.get_running_loop().call_soon(enter_dry)
            return False
        return True

    async def save_recovery(automations, unsent, prior_confirmation):
        assert prior_confirmation is None
        await asyncio.sleep(0)
        assert hass.states.get(head).state == "dry"
        recovery.append((automations, unsent and unsent["entity_id"]))

    monkeypatch.setattr(adapter, "_async_arm_scheduler_guard", arm_guard)
    adapter.set_pre_dispatch_recovery_callback(save_recovery)
    action = _action({
        "hvac_mode": "cool", "target_temperature": 19, "enable_zones": True,
        "configured_zones_only": action_requests_sync,
    })
    result = asyncio.run(adapter.async_execute(action))

    assert result.reason == expected_reason
    assert result.capability_issues == (HVAC_DRY_ZONE_TARGETS_ABSENT,)
    assert result.rollback_succeeded is True
    assert result.saved_main_state == result.saved_zone_states == {}
    assert recovery == [({} if boundary == "initial" else {automation: "on"}, head if boundary == "head" else None)]
    assert [(domain, service) for domain, service, _ in hass.services.calls] == (
        [] if boundary == "initial" else [("automation", "turn_off"), ("automation", "turn_on")]
    )


def test_failed_guard_rechecks_dry_after_saving_manual_zone_override(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: "on",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone], CONF_CLIMATE_AUTOMATIONS: [automation],
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})

    async def fail_guard():
        adapter.set_zone_manual_override_check(lambda: {zone})
        return False

    async def persist_override(zones):
        assert zones == {zone}
        await asyncio.sleep(0)
        hass.states.values[head] = FakeState("dry", {"temperature": 21})
        hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    monkeypatch.setattr(adapter, "_async_arm_scheduler_guard", fail_guard)
    adapter.set_zone_manual_override_persistence_callback(persist_override)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "cool", "target_temperature": 20, "enable_zones": True, "configured_zones_only": True,
    })))

    assert result.reason == HVAC_DRY_ZONE_TARGETS_ABSENT
    assert result.rollback_succeeded is True
    assert result.saved_automation_states == result.saved_zone_states == result.saved_main_state == {}
    assert not hass.services.calls


def test_dry_from_successful_guard_blocks_suppression_when_last_run_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head, zone, automation = "climate.daikin", "climate.zone", "automation.climate"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
        automation: FakeState("off", {"current": 1}),
        "input_boolean.scheduler_change": "off",
        "timer.scheduler_guard": "idle",
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: head,
        CONF_CLIMATE_ZONES: [zone],
        CONF_CLIMATE_AUTOMATIONS: [automation],
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
    })
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    original_dispatch = hass.services.async_call

    async def dispatch(domain, service, data, **kwargs):
        await original_dispatch(domain, service, data, **kwargs)
        if (domain, service) == ("timer", "start"):
            hass.states.values[automation] = FakeState("off", {"current": 0})
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})

    monkeypatch.setattr(hass.services, "async_call", dispatch)
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.reason == HVAC_DRY_ZONE_TARGETS_ABSENT
    assert result.capability_refused
    assert not result.applied
    assert not result.command_sent
    assert [(domain, service) for domain, service, _ in hass.services.calls] == [
        ("timer", "start"), ("input_boolean", "turn_on"),
    ]


@pytest.mark.parametrize("automation_activity", [
    "unknown", "running", "ends_during_guard", "ends_before_dispatch", "mixed",
])
@pytest.mark.parametrize("suppression_only", [False, True])
def test_takeover_result_counts_dispatched_automation_suppression(
    monkeypatch: pytest.MonkeyPatch, automation_activity: str, suppression_only: bool,
) -> None:
    head, automation, other = "climate.daikin", "automation.climate", "automation.other"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        automation: FakeState("off", {} if automation_activity == "unknown" else {"current": 1}),
    })
    automations = [automation]
    if automation_activity == "mixed":
        hass.states.values[other] = FakeState("off", {})
        automations.append(other)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_AUTOMATIONS: automations})
    guard_calls = 0

    async def arm_guard():
        nonlocal guard_calls
        guard_calls += 1
        if automation_activity in {"ends_during_guard", "mixed"} or (
            automation_activity == "ends_before_dispatch" and guard_calls == 2
        ):
            hass.states.values[automation] = FakeState("off", {"current": 0})
        return True

    monkeypatch.setattr(adapter, "_async_arm_scheduler_guard", arm_guard)
    desired = {"suppress_automations": True} if suppression_only else {"hvac_mode": "cool"}
    result = asyncio.run(adapter.async_execute(_action(desired)))

    assert result.applied is True
    assert result.command_sent is (automation_activity == "running")
    expected_reason = "hvac_automations_suppressed" if suppression_only else "hvac_action_applied"
    assert result.reason == (expected_reason if automation_activity == "running" else "already_in_desired_hvac_state")
    if automation_activity == "ends_during_guard":
        assert not hass.services.calls
    else:
        dispatched = other if automation_activity == "mixed" else automation
        assert hass.services.calls == [("automation", "turn_off", {"entity_id": dispatched, "stop_actions": True})]


def test_dry_intent_retirement_failure_leaves_head_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({
        head: FakeState("cool", {"temperature": 21}),
        zone: FakeState("cool", {"zone_id": 0, "temperature": 21}),
    })
    registration = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registration)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]})
    adapter.set_zone_control_context({CONF_HVAC_PRECONDITION_CONFIGURED_ZONES_ONLY: True}, {})
    retirement_failed = False

    async def persist(record):
        nonlocal retirement_failed
        if record is not None and not retirement_failed:
            hass.states.values[head] = FakeState("dry", {"temperature": 21})
            hass.states.values[zone] = FakeState("dry", {"zone_id": 0})
        if record is None and not retirement_failed:
            retirement_failed = True
            raise OSError("confirmation retirement was not made durable")

    adapter.set_confirmation_persistence_callback(persist)
    with pytest.raises(OSError, match="retirement was not made durable"):
        asyncio.run(adapter.async_execute(_action({"hvac_mode": "off"})))

    assert hass.states.get(head).state == "dry"
    assert hass.services.calls == []


def test_hvac_action_fails_closed_when_scheduler_guard_is_incomplete() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "input_boolean.scheduler_change": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "climate_scheduler_guard_failed"
    assert result.rollback_succeeded is False
    assert hass.services.calls == []


def test_hvac_action_leaves_failed_guard_to_finite_expiry_without_touching_actuators() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "input_boolean.scheduler_change": "off",
            "timer.scheduler_guard": "idle",
        }
    )
    hass.services.fail_services.add(("input_boolean", "turn_on"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.reason == "climate_scheduler_guard_failed"
    assert hass.services.calls == [
        (
            "timer",
            "start",
            {"entity_id": "timer.scheduler_guard", "duration": 191},
        ),
        ("input_boolean", "turn_on", {"entity_id": "input_boolean.scheduler_change"}),
    ]


def test_hvac_guard_fails_when_timer_does_not_confirm(monkeypatch: Any) -> None:
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "input_boolean.scheduler_change": "off",
            "timer.scheduler_guard": "idle",
        }
    )
    hass.services.noop_entities.add("timer.scheduler_guard")
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.reason == "climate_scheduler_guard_failed"
    assert hass.services.calls == [
        (
            "timer",
            "start",
            {"entity_id": "timer.scheduler_guard", "duration": 11},
        ),
    ]


def test_hvac_guard_cleanup_service_errors_remain_fail_closed() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "input_boolean.scheduler_change": "off",
            "timer.scheduler_guard": "idle",
        }
    )
    hass.services.fail_services.update(
        {
            ("input_boolean", "turn_on"),
            ("input_boolean", "turn_off"),
            ("timer", "cancel"),
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.reason == "climate_scheduler_guard_failed"
    assert all(domain not in {"climate", "automation", "switch"} for domain, _, _ in hass.services.calls)


def test_hvac_restore_fails_closed_when_scheduler_guard_is_incomplete() -> None:
    hass = FakeHass(
        {
            "automation.climate": "off",
            "input_boolean.scheduler_change": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        },
    )

    result = asyncio.run(adapter.async_restore({"automation.climate": "on"}))

    assert result.applied is False
    assert result.reason == "climate_scheduler_guard_failed"
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert hass.services.calls == []


def test_hvac_action_only_calls_services_for_fields_that_differ() -> None:
    target_hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23}), "automation.climate": "off"})
    target_adapter = DaikinHVACAdapter(
        target_hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    mode_hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 20}), "automation.climate": "off"})
    mode_adapter = DaikinHVACAdapter(
        mode_hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    target_result = asyncio.run(target_adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 19})))
    mode_result = asyncio.run(mode_adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 20})))

    assert target_result.applied is True
    assert target_hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 19}),
    ]
    assert mode_result.applied is True
    assert mode_hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("climate", "set_hvac_mode", {"entity_id": "climate.daikin", "hvac_mode": "cool"}),
    ]


@pytest.mark.parametrize("during_call", [False, True])
def test_shutdown_schedule_recovery(monkeypatch: pytest.MonkeyPatch, during_call: bool) -> None:
    """Shutdown can snapshot Off before a successful turn_on reaches the state machine."""
    schedules = {f"automation.schedule_{i}": "on" for i in range(4)}
    original_states = {**schedules, "automation.disabled": "off"}
    before = dict.fromkeys(original_states, "off")
    hass = FakeHass(dict(before))
    monkeypatch.setattr(hass, "state", CoreState.running if during_call else CoreState.stopping, raising=False)
    call = hass.services.async_call

    async def stopping_call(*args: Any, **kwargs: Any) -> None:
        await call(*args, **kwargs)
        monkeypatch.setattr(hass, "state", CoreState.stopping)

    monkeypatch.setattr(hass.services, "async_call", stopping_call)
    data = {CONF_CLIMATE_AUTOMATIONS: list(before)}
    result = asyncio.run(DaikinHVACAdapter(hass, data).async_restore(original_states))
    assert result.saved_automation_states == schedules
    assert result.rollback_succeeded is False
    assert hass.states.values == original_states

    restarted = FakeHass(dict(before))
    restarted.states.values["automation.schedule_0"] = "on"
    released = asyncio.run(DaikinHVACAdapter(restarted, data).async_restore(result.saved_automation_states))
    assert released.rollback_succeeded is True
    assert released.saved_automation_states == {}
    assert restarted.states.values == original_states
    assert len(restarted.services.calls) == 3


def test_hvac_restore_returns_automation_to_saved_state() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    result = asyncio.run(adapter.async_restore({"automation.climate": "on"}))
    assert result.applied is True
    assert result.reason == "hvac_control_released"
    assert hass.services.calls == [
        ("automation", "turn_on", {"entity_id": "automation.climate"}),
    ]


@pytest.mark.parametrize(
    "saved_target",
    [{}, {"target_temp_low": 18}],
)
def test_hvac_restore_retains_unrestorable_climate_zone_snapshot(
    saved_target: dict[str, Any],
) -> None:
    hass = FakeHass({"climate.zone_temperature": FakeState("heat", {"temperature": 23})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_CLIMATE_ZONES: ["climate.zone_temperature"]},
    )

    result = asyncio.run(
        adapter.async_restore(
            saved_zone_states={"climate.zone_temperature": saved_target},
        )
    )

    assert result.applied is False
    assert result.reason == "hvac_release_failed"
    assert result.rollback_succeeded is False
    assert result.saved_zone_states == {
        "climate.zone_temperature": saved_target,
    }
    assert hass.services.calls == []


@pytest.mark.parametrize("head_state", [None, FakeState("heat", {"temperature": 21, "assumed_state": True})])
def test_hvac_action_fails_closed_when_climate_unavailable(head_state) -> None:
    hass = FakeHass({"automation.climate": "on"})
    if head_state is not None:
        hass.states.values["climate.daikin"] = head_state
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat"})))
    assert result.applied is False
    assert result.reason == "daikin_climate_unavailable"
    assert result.rollback_succeeded is True
    assert hass.services.calls == []


@pytest.mark.parametrize(("domain", "entity", "service", "initial", "requested"), [
    ("climate", "climate.daikin", "set_temperature", FakeState("heat", {"temperature": 19}), {"temperature": 21}),
    ("switch", "switch.zone", "turn_on", FakeState("off"), {}),
])
def test_assumed_feedback_refuses_dispatch_and_discards_unsent_intent(domain, entity, service, initial, requested):
    hass = FakeHass({entity: initial})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["switch.zone"]})
    persisted = []

    async def persist(record):
        persisted.append(record)
        if record is not None:
            hass.states.values[entity] = FakeState(initial.state, {"assumed_state": True})

    adapter.set_confirmation_persistence_callback(persist)
    if domain == "switch":
        hass.states.values[entity] = FakeState("off", {"assumed_state": True})
    with pytest.raises(hvac_adapter_module.DeviceTargetUnavailable, match="hvac_feedback_assumed"):
        asyncio.run(adapter._async_command(hass, domain, service, {"entity_id": entity, **requested}))
    assert not hass.services.calls
    assert adapter._recovery_confirmation is None
    if domain == "climate":
        assert persisted[0]["requested"] == requested and persisted[-1] is None
    else:
        assert not persisted


def test_assumed_match_cannot_confirm_hvac_or_complete_restoration(monkeypatch):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    entity = "climate.daikin"
    baseline = {"hvac_mode": "heat", "target_temperature": 19}
    hass = FakeHass({entity: FakeState("heat", {"temperature": 19, "assumed_state": True})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: entity})

    async def run():
        assert not await adapter._async_confirm_hvac_state(entity, baseline)
        blocked = await adapter.async_restore(saved_main_state=baseline)
        assert not blocked.applied and blocked.saved_main_state == baseline
        assert not hass.services.calls
        hass.states.values[entity] = FakeState("heat", {"temperature": 19})
        restored = await adapter.async_restore(saved_main_state=blocked.saved_main_state)
        assert restored.applied and not restored.saved_main_state
        assert not hass.services.calls

    asyncio.run(run())


def test_assumed_head_prevents_dependent_zone_dispatch_after_persistence():
    head, zone = "climate.daikin", "climate.zone"
    hass = FakeHass({head: FakeState("heat", {"temperature": 19}), zone: FakeState("heat", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: head, CONF_CLIMATE_ZONES: [zone]})
    persisted = []

    async def persist(record):
        persisted.append(record)
        if record and record["entity_id"] == zone:
            hass.states.values[head].attributes["assumed_state"] = True

    adapter.set_confirmation_persistence_callback(persist)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "heat", "target_temperature": 21, "enable_zones": True, "configured_zones_only": True,
    })))
    assert not result.applied
    assert result.saved_main_state["target_temperature"] == 19
    assert [(service, values["entity_id"]) for _, service, values in hass.services.calls] == [("set_temperature", head)]
    assert persisted[-1] is None


def test_hvac_action_fails_closed_when_takeover_snapshot_is_incomplete() -> None:
    automation_hass = FakeHass({"climate.daikin": "heat"})
    automation_adapter = DaikinHVACAdapter(
        automation_hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    zone_hass = FakeHass({"climate.daikin": "heat"})
    zone_adapter = DaikinHVACAdapter(
        zone_hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: "switch.zone",
        },
    )

    automation_result = asyncio.run(automation_adapter.async_execute(_action({"hvac_mode": "heat"})))
    zone_result = asyncio.run(zone_adapter.async_execute(_action({"hvac_mode": "heat", "enable_zones": True})))

    assert automation_result.reason == "climate_automation_unavailable"
    assert automation_result.rollback_succeeded is True
    assert automation_hass.services.calls == []
    assert zone_result.reason == "climate_zone_unavailable"
    assert zone_result.rollback_succeeded is True
    assert zone_hass.services.calls == []


def test_hvac_action_still_acquires_automation_when_climate_already_matches() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 20})))
    assert result.applied is True
    assert result.reason == "hvac_action_applied"
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True})
    ]


def test_hvac_action_fails_when_automation_does_not_confirm_disabled(monkeypatch: object) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 19}),
            "automation.climate": "on",
        }
    )
    hass.services.noop_entities.add("automation.climate")
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    async def state_not_confirmed(entity_id: str, expected_state: str) -> bool:
        return expected_state == "on"

    monkeypatch.setattr(adapter, "_async_confirm_state", state_not_confirmed)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 20})))

    assert result.applied is False
    assert result.reason == "hvac_automation_service_failed"
    assert result.rollback_succeeded is True
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
    ]


def test_hvac_action_rolls_back_when_climate_state_is_not_confirmed(monkeypatch: object) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("off", {"temperature": 18}),
            "automation.climate": "on",
            "switch.zone": "off",
        }
    )
    hass.services.noop_entities.add("climate.daikin")
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_ZONES: "switch.zone",
        },
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.hvac_adapter._STATE_CONFIRMATION_TIMEOUT_SECONDS",
        0.0,
    )
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "hvac_state_confirmation_failed"
    assert result.rollback_succeeded is True
    assert hass.states.values["automation.climate"] == "on"
    assert hass.states.values["switch.zone"] == "off"
    assert hass.states.get("climate.daikin") == FakeState("off", {"temperature": 18})


def test_mode_recall_waits_for_live_daikin_delay_before_setting_target(monkeypatch):
    """Scale the observed 7.27 s device delay, retaining the production wait ratio."""
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    timeout = hvac_adapter_module._STATE_CONFIRMATION_TIMEOUT_SECONDS
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", timeout / 10)
    original = hass.services.async_call

    async def delayed_mode(domain, service, data, **kwargs):
        if service != "set_hvac_mode":
            await original(domain, service, data, **kwargs)
            return
        hass.services.calls.append((domain, service, data))
        asyncio.get_running_loop().call_later(
            0.727, hass.states.values.__setitem__, "climate.daikin", FakeState("cool", {"temperature": 24}),
        )

    hass.services.async_call = delayed_mode
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19})))
    assert result.applied is True
    assert hass.states.get("climate.daikin") == FakeState("cool", {"temperature": 19})
    assert [service for domain, service, data in hass.services.calls if service == "set_hvac_mode"] == ["set_hvac_mode"]


def test_hvac_action_waits_for_delayed_climate_state_confirmation() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    original_call = hass.services.async_call

    async def delayed_mode_change(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if domain != "climate" or service != "set_hvac_mode":
            await original_call(domain, service, data, blocking)
            return
        hass.services.calls.append((domain, service, data))
        asyncio.get_running_loop().call_later(
            0.02,
            hass.states.values.__setitem__,
            data["entity_id"],
            data["hvac_mode"],
        )

    hass.services.async_call = delayed_mode_change

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is True
    assert result.reason == "hvac_action_applied"


def test_hvac_action_does_not_reassert_an_uncertain_target(monkeypatch: object) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 19}),
            "automation.climate": "off",
            "input_boolean.scheduler_change": "off",
            "timer.scheduler_guard": "idle",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    original_call = hass.services.async_call
    temperature_calls = 0

    async def overwrite_first_target(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal temperature_calls
        await original_call(domain, service, data, blocking)
        if domain == "climate" and service == "set_temperature":
            temperature_calls += 1
            if temperature_calls == 1:
                hass.states.values[data["entity_id"]] = FakeState("heat", {"temperature": 19})

    hass.services.async_call = overwrite_first_target
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 24})))

    assert result.applied is False
    assert result.rollback_succeeded is True
    assert temperature_calls == 1
    assert hass.states.get("climate.daikin") == FakeState("heat", {"temperature": 19})
    assert not any(domain == "timer" for domain, _, _ in hass.services.calls)


def test_hvac_failure_preserves_originally_revealed_active_mode(monkeypatch: object) -> None:
    hass = FakeHass({"climate.daikin": FakeState("off", {"temperature": 19})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    original_call = hass.services.async_call
    temperature_calls = 0
    persisted_main_states: list[dict[str, Any]] = []

    async def reveal_cool_then_overwrite_first_target(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal temperature_calls
        if domain == "climate" and service == "turn_on":
            hass.services.calls.append((domain, service, data))
            hass.states.values[data["entity_id"]] = FakeState(
                "cool",
                {"temperature": 19},
            )
            return
        await original_call(domain, service, data, blocking)
        if domain == "climate" and service == "set_temperature":
            temperature_calls += 1
            if temperature_calls == 1:
                current = hass.states.get(data["entity_id"])
                hass.states.values[data["entity_id"]] = FakeState(
                    "heat" if current is None else current.state,
                    {"temperature": 19},
                )

    async def persist_main_state(saved_state: dict[str, Any]) -> None:
        persisted_main_states.append(dict(saved_state))

    hass.services.async_call = reveal_cool_then_overwrite_first_target
    adapter.set_main_state_persistence_callback(persist_main_state)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 24})))

    assert result.applied is False
    assert result.rollback_succeeded is False
    assert result.saved_main_state["rollback_active_hvac_mode"] == "cool"
    assert len(persisted_main_states) == 2
    assert all(state["rollback_active_hvac_mode"] == "cool" for state in persisted_main_states)


def test_hvac_action_audits_command_after_initially_matching_state_drifts() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 24}),
            "automation.climate": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    original_call = hass.services.async_call

    async def finish_inflight_schedule(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        await original_call(domain, service, data, blocking)
        if domain == "automation" and service == "turn_off":
            hass.states.values["climate.daikin"] = FakeState("heat", {"temperature": 19})

    hass.services.async_call = finish_inflight_schedule

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 24})))

    assert result.applied is True
    assert result.reason == "hvac_action_applied"
    assert result.command_sent is True
    assert hass.states.get("climate.daikin") == FakeState("heat", {"temperature": 24})
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 24}),
    ]


def test_hvac_on_confirmation_waits_and_apply_rejects_missing_state(
    monkeypatch: object,
) -> None:
    hass = FakeHass({"climate.daikin": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})

    async def exercise() -> None:
        asyncio.get_running_loop().call_later(
            0.01,
            hass.states.values.__setitem__,
            "climate.daikin",
            "heat",
        )
        assert await adapter._async_confirm_hvac_on("climate.daikin") is True
        with pytest.raises(RuntimeError, match="climate state unavailable"):
            await adapter._async_apply_hvac_state("climate.missing", {"hvac_mode": "heat"})

    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.1)
    asyncio.run(exercise())


def test_hvac_apply_does_not_send_mode_before_turn_on_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = FakeHass({"climate.daikin": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})

    async def never_confirms_on(entity_id: str) -> bool:
        return False

    monkeypatch.setattr(adapter, "_async_confirm_hvac_on", never_confirms_on)

    with pytest.raises(RuntimeError, match="turn-on was not confirmed"):
        asyncio.run(
            adapter._async_apply_hvac_state(
                "climate.daikin",
                {"hvac_mode": "heat", "target_temperature": 24},
            )
        )

    assert hass.services.calls == [("climate", "turn_on", {"entity_id": "climate.daikin"})]


def test_hvac_apply_does_not_send_target_before_mode_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass = FakeHass({"climate.daikin": FakeState("cool", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})

    async def never_confirms_mode(entity_id: str, desired_state: dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(adapter, "_async_confirm_hvac_state", never_confirms_mode)

    with pytest.raises(RuntimeError, match="HVAC mode was not confirmed"):
        asyncio.run(
            adapter._async_apply_hvac_state(
                "climate.daikin",
                {"hvac_mode": "heat", "target_temperature": 24},
            )
        )

    assert hass.services.calls == [
        (
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.daikin", "hvac_mode": "heat"},
        )
    ]


def test_hvac_away_off_does_not_enable_takeover_zones() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "automation.climate": "on",
            "switch.zone": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_ZONES: ["switch.zone"],
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "off"})))

    assert result.applied is True
    assert result.saved_zone_states == {}
    assert hass.states.values["switch.zone"] == "off"
    assert ("switch", "turn_on", {"entity_id": "switch.zone"}) not in hass.services.calls


def test_hvac_suppression_disables_automations_without_climate_call() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on"})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))
    assert result.applied is True
    assert result.reason == "hvac_automations_suppressed"
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
    ]


def test_hvac_suppression_stops_actions_when_automation_is_already_off() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))
    assert result.applied is True
    assert result.reason == "already_in_desired_hvac_state"
    assert result.saved_automation_states == {}
    assert result.command_sent is False
    assert hass.services.calls == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
    ]


def test_hvac_suppression_honors_manual_main_change_during_disable() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )
    manual_override = False
    persistence_boundaries: list[int] = []
    original_call = hass.services.async_call

    async def apply_manual_change(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_call(domain, service, data, blocking)
        if domain == "automation" and service == "turn_off":
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True

    async def persist_manual_supersession() -> None:
        persistence_boundaries.append(len(hass.services.calls))

    hass.services.async_call = apply_manual_change
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert persistence_boundaries == [1]
    assert hass.states.get("automation.climate").state == "on"
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24


def test_hvac_action_fails_closed_when_automation_service_fails() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on"})
    hass.services.fail_services.add(("automation", "turn_off"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "hvac_automation_service_failed"
    assert result.saved_automation_states == {}
    assert result.rollback_succeeded is True
    assert hass.states.values["climate.daikin"] == "heat"


def test_hvac_action_fails_closed_when_climate_service_fails() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    hass.services.fail_services.add(("climate", "set_hvac_mode"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "hvac_control_service_failed"
    assert result.rollback_succeeded is True
    assert hass.states.values["climate.daikin"] == "heat"
    assert hass.states.values["automation.climate"] == "off"


def test_hvac_partial_automation_failure_restores_every_changed_automation() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "automation.first": "on",
            "automation.second": "on",
        }
    )
    original_call = hass.services.async_call

    async def fail_second_disable(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if service == "turn_off" and data["entity_id"] == "automation.second":
            raise RuntimeError("second automation failed")
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_second_disable
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.first,automation.second",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "hvac_automation_service_failed"
    assert result.rollback_succeeded is True
    assert result.saved_automation_states == {}
    assert hass.states.values["automation.first"] == "on"
    assert hass.states.values["automation.second"] == "on"


def test_hvac_suppression_failure_uses_transactional_rollback() -> None:
    hass = FakeHass(
        {
            "climate.daikin": "heat",
            "automation.first": "on",
            "automation.second": "on",
        }
    )
    original_call = hass.services.async_call

    async def fail_second_disable(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if service == "turn_off" and data["entity_id"] == "automation.second":
            raise RuntimeError("second automation failed")
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_second_disable
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.first,automation.second",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.applied is False
    assert result.reason == "hvac_automation_service_failed"
    assert result.rollback_succeeded is True
    assert hass.states.values["automation.first"] == "on"


def test_hvac_disable_exception_after_side_effect_restores_failing_automation() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on"})
    original_call = hass.services.async_call

    async def apply_then_fail(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        await original_call(domain, service, data, blocking)
        if domain == "automation" and service == "turn_off":
            raise RuntimeError("handler failed after applying state")

    hass.services.async_call = apply_then_fail
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))

    assert result.applied is False
    assert result.reason == "hvac_automation_service_failed"
    assert result.rollback_succeeded is True
    assert result.saved_automation_states == {}
    assert hass.states.values["automation.climate"] == "on"


def test_hvac_climate_failure_restores_disabled_automation() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on"})
    hass.services.fail_services.add(("climate", "set_hvac_mode"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "hvac_control_service_failed"
    assert result.rollback_succeeded is True
    assert hass.states.values["automation.climate"] == "on"


def test_hvac_failed_compensation_retains_unresolved_automation_state() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on"})
    original_call = hass.services.async_call

    async def fail_climate_and_rollback(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if domain == "climate" or (service == "turn_on" and data["entity_id"] == "automation.climate"):
            raise RuntimeError("service failed")
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_climate_and_rollback
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))

    assert result.applied is False
    assert result.reason == "hvac_acquisition_rollback_failed"
    assert result.rollback_succeeded is False
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert hass.states.values["automation.climate"] == "off"


def test_hvac_restore_reports_service_failure() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    hass.services.fail_services.add(("automation", "turn_on"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    result = asyncio.run(adapter.async_restore({"automation.climate": "on"}))

    assert result.applied is False
    assert result.reason == "hvac_release_failed"
    assert hass.states.values["automation.climate"] == "off"


def test_hvac_release_action_routes_through_transactional_restore() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off", "switch.zone": "on"})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_ZONES: "switch.zone",
        },
    )
    action = _action({"release_reason": "peak_end"})
    action.kind = ActionKind.RELEASE_HVAC

    result = asyncio.run(adapter.async_execute(action))

    assert result.applied is True
    assert result.reason == "hvac_control_released"
    assert hass.states.values["automation.climate"] == "off"


def test_hvac_zone_acquisition_failure_compensates_automation_and_zone() -> None:
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": "on", "switch.zone": "off"})
    hass.services.fail_services.add(("switch", "turn_on"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_ZONES: ["switch.zone"],
        },
    )

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "enable_zones": True})))

    assert result.applied is False
    assert result.reason == "hvac_zone_service_failed"
    assert result.rollback_succeeded is True
    assert hass.states.values["automation.climate"] == "on"
    assert hass.states.values["switch.zone"] == "off"


def test_hvac_zone_release_failure_is_retained_for_retry() -> None:
    hass = FakeHass({"climate.daikin": "heat", "switch.zone": "on"})
    hass.services.fail_services.add(("switch", "turn_off"))
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["switch.zone"]},
    )

    result = asyncio.run(adapter.async_restore({}, {"switch.zone": "off"}))

    assert result.applied is False
    assert result.reason == "hvac_release_failed"
    assert result.saved_zone_states == {"switch.zone": "off"}
    assert adapter._zone_entities() == ["switch.zone"]
    adapter.entry_data[CONF_CLIMATE_ZONES] = object()
    assert adapter._zone_entities() == []


def test_hvac_zone_state_mismatch_fails_acquisition_and_release_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)
    acquisition_hass = FakeHass(
        {
            "climate.daikin": "heat",
            "automation.climate": "on",
            "switch.zone": "off",
        }
    )
    acquisition_hass.services.noop_entities.add("switch.zone")
    acquisition_adapter = DaikinHVACAdapter(
        acquisition_hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
            CONF_CLIMATE_ZONES: ["switch.zone"],
        },
    )

    acquisition_result = asyncio.run(
        acquisition_adapter.async_execute(_action({"hvac_mode": "heat", "enable_zones": True}))
    )

    assert acquisition_result.applied is False
    assert acquisition_result.reason == "hvac_zone_service_failed"
    assert acquisition_result.rollback_succeeded is True
    assert acquisition_hass.states.values["switch.zone"] == "off"
    assert acquisition_hass.states.values["automation.climate"] == "on"

    release_hass = FakeHass({"switch.zone": "on"})
    release_hass.services.noop_entities.add("switch.zone")
    release_result = asyncio.run(DaikinHVACAdapter(release_hass, {}).async_restore({}, {"switch.zone": "off"}))

    assert release_result.applied is False
    assert release_result.reason == "hvac_release_failed"
    assert release_result.saved_zone_states == {"switch.zone": "off"}


def test_hvac_automation_state_mismatch_is_retained_for_release_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)
    hass = FakeHass({"automation.climate": "off"})
    hass.services.noop_entities.add("automation.climate")
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_CLIMATE_AUTOMATIONS: "automation.climate"},
    )

    result = asyncio.run(adapter.async_restore({"automation.climate": "on"}))

    assert result.applied is False
    assert result.reason == "hvac_release_failed"
    assert result.rollback_succeeded is False
    assert result.saved_automation_states == {"automation.climate": "on"}


def test_hvac_release_waits_for_delayed_automation_state_confirmation() -> None:
    hass = FakeHass({"automation.climate": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_CLIMATE_AUTOMATIONS: "automation.climate"})

    async def delayed_turn_on(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        hass.services.calls.append((domain, service, data))
        asyncio.get_running_loop().call_later(
            0.02,
            hass.states.values.__setitem__,
            data["entity_id"],
            "on",
        )

    hass.services.async_call = delayed_turn_on

    result = asyncio.run(adapter.async_restore({"automation.climate": "on"}))

    assert result.applied is True
    assert result.reason == "hvac_control_released"
    assert result.saved_automation_states == {}


def test_hvac_zone_release_skips_entities_already_at_the_saved_state() -> None:
    hass = FakeHass(
        {
            "switch.already_on": "on",
            "input_boolean.restore_off": "on",
        }
    )
    adapter = DaikinHVACAdapter(hass, {})

    result = asyncio.run(
        adapter.async_restore(
            {},
            {
                "switch.already_on": "on",
                "input_boolean.restore_off": "off",
            },
        )
    )

    assert result.rollback_succeeded is True
    assert hass.services.calls == [("input_boolean", "turn_off", {"entity_id": "input_boolean.restore_off"})]


def test_hvac_release_restores_persisted_main_state() -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )

    result = asyncio.run(
        adapter.async_restore(
            {},
            {},
            {"hvac_mode": "heat", "target_temperature": 20},
        )
    )

    assert result.applied is True
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert hass.states.get("climate.daikin").attributes["temperature"] == 20


def test_hvac_release_preserves_manual_main_change_during_restore() -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    manual_override = False
    supersession_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def async_call_with_manual_override(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if domain == "climate" and service == "set_temperature":
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    hass.services.async_call = async_call_with_manual_override
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(
        adapter.async_restore(
            {},
            {},
            {"hvac_mode": "heat", "target_temperature": 20},
        )
    )

    assert result.applied is True
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert supersession_boundaries == [1]
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24


def test_hvac_release_retains_invalid_main_state() -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    invalid_main_state = {"unsupported": "state"}

    result = asyncio.run(adapter.async_restore({}, {}, invalid_main_state))

    assert result.applied is False
    assert result.reason == "hvac_release_failed"
    assert result.rollback_succeeded is False
    assert result.saved_main_state == invalid_main_state
    assert hass.services.calls == []


def test_hvac_action_rejects_unsupported_kind_and_empty_desired_state() -> None:
    hass = FakeHass({"climate.daikin": "heat"})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    unsupported = _action({"hvac_mode": "heat"})
    unsupported.kind = ActionKind.EV_START

    unsupported_result = asyncio.run(adapter.async_execute(unsupported))
    empty_result = asyncio.run(adapter.async_execute(_action({})))

    assert unsupported_result.reason == "unsupported_hvac_action"
    assert empty_result.reason == "hvac_desired_state_empty"


def test_hvac_release_preserves_automation_that_was_saved_off() -> None:
    hass = FakeHass({"automation.climate": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_CLIMATE_AUTOMATIONS: "automation.climate"})

    restored = asyncio.run(adapter.async_restore({"automation.climate": "off"}))
    empty = asyncio.run(adapter.async_restore({}))

    assert restored.applied is True
    assert restored.reason == "hvac_control_released"
    assert empty.applied is True
    assert empty.reason == "hvac_control_released"
    assert ("automation", "turn_on", {"entity_id": "automation.climate"}) not in hass.services.calls
    assert hass.states.values["automation.climate"] == "off"


def test_hvac_takeover_turns_on_climate_and_zones_then_release_restores_zones() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("off", {"temperature": 20}),
            "automation.climate": "on",
            "switch.living": "off",
            "input_boolean.study": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
            CONF_CLIMATE_ZONES: ["switch.living", "input_boolean.study"],
        },
    )
    turn_on_feedback_phases: list[bool] = []
    coupled_zone_feedback_phases: list[tuple[str | None, str | None, str | None]] = []
    adapter.set_turn_on_feedback_callback(turn_on_feedback_phases.append)
    adapter.set_coupled_zone_feedback_callback(
        lambda entity_id, state, context_id: coupled_zone_feedback_phases.append((entity_id, state, context_id))
    )

    acquired = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                }
            )
        )
    )
    released = asyncio.run(adapter.async_restore(acquired.saved_automation_states, acquired.saved_zone_states))

    assert acquired.saved_zone_states == {"switch.living": "off", "input_boolean.study": "on"}
    assert turn_on_feedback_phases == [True, False]
    assert coupled_zone_feedback_phases[0][:2] == ("switch.living", "on")
    assert coupled_zone_feedback_phases[0][2]
    assert coupled_zone_feedback_phases[1] == (None, None, None)
    assert coupled_zone_feedback_phases[2][:2] == ("switch.living", "off")
    assert coupled_zone_feedback_phases[2][2]
    assert coupled_zone_feedback_phases[3] == (None, None, None)
    zone_service_contexts = [
        context
        for call, context in zip(hass.services.calls, hass.services.contexts, strict=True)
        if call[2].get("entity_id") == "switch.living"
    ]
    assert [context.id for context in zone_service_contexts] == [
        coupled_zone_feedback_phases[0][2],
        coupled_zone_feedback_phases[2][2],
    ]
    assert hass.services.calls[:5] == [
        ("automation", "turn_off", {"entity_id": "automation.climate", "stop_actions": True}),
        ("switch", "turn_on", {"entity_id": "switch.living"}),
        ("climate", "turn_on", {"entity_id": "climate.daikin"}),
        ("climate", "set_hvac_mode", {"entity_id": "climate.daikin", "hvac_mode": "heat"}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 23}),
    ]
    assert released.reason == "hvac_control_released"
    assert hass.states.values["switch.living"] == "off"
    assert hass.states.values["automation.climate"] == "on"


def test_hvac_takeover_sets_main_and_zone_climate_targets() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.living_temperature": FakeState("heat", {"temperature": 21}),
            "climate.bedrooms_temperature": FakeState("heat", {"temperature": 22}),
            "switch.living": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: [
                "switch.living",
                "climate.living_temperature",
                "climate.bedrooms_temperature",
            ],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is True
    assert result.saved_zone_states == {
        "switch.living": "off",
        "climate.living_temperature": {"target_temperature": 21},
        "climate.bedrooms_temperature": {"target_temperature": 22},
    }
    assert adapter.takeover_snapshot() == (
        {},
        {
            "switch.living": "on",
            "climate.living_temperature": {"target_temperature": 23},
            "climate.bedrooms_temperature": {"target_temperature": 23},
        },
    )
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.living"}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 23}),
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.living_temperature", "temperature": 23},
        ),
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.bedrooms_temperature", "temperature": 23},
        ),
    ]

    released = asyncio.run(adapter.async_restore({}, result.saved_zone_states))

    assert released.reason == "hvac_control_released"
    assert hass.states.get("climate.living_temperature").attributes["temperature"] == 21
    assert hass.states.get("climate.bedrooms_temperature").attributes["temperature"] == 22


def test_hvac_disabled_zone_synchronization_leaves_climate_targets_unchanged() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "switch.living": "off",
            "climate.living_temperature": FakeState("heat", {"temperature": 21}),
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["switch.living", "climate.living_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": False,
                }
            )
        )
    )

    assert result.applied is True
    assert result.saved_zone_states == {"switch.living": "off"}
    assert hass.states.get("climate.daikin").attributes["temperature"] == 23
    assert hass.states.get("climate.living_temperature").attributes["temperature"] == 21
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.living"}),
        ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 23}),
    ]


def test_coupled_zone_feedback_is_context_scoped_during_takeover_and_release() -> None:
    entry_data = {
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_CLIMATE_ZONES: ["switch.living", "climate.living_temperature"],
    }
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "switch.living": "off",
            "climate.living_temperature": FakeState(
                "off",
                {"temperature": 20},
            ),
        }
    )
    adapter = DaikinHVACAdapter(hass, entry_data)
    # A paused zone can reopen only with a baseline established while its
    # original mode was visible, rather than inferring a mode from off feedback.
    adapter.set_zone_control_context({}, {
        "main_state": {"hvac_mode": "heat", "target_temperature": 20},
        "zone_states": {"climate.living_temperature": {"target_temperature": 20}},
    })
    pending: dict[str, Any] = {
        "enable_zones": True,
        "configured_zones_only": True,
        "target_temperature": 23,
    }
    planner_feedback: list[bool] = []
    pending_conflicts: list[str | None] = []
    unrelated_feedback: list[bool] = []

    def set_coupled_feedback(
        actuator_entity_id: str | None,
        state: str | None,
        context_id: str | None,
    ) -> None:
        pending["coupled_zone_feedback_expected"] = (
            None
            if state is None
            else {
                "actuator_entity_id": actuator_entity_id,
                "context_id": context_id,
                "state": state,
            }
        )

    def zone_event(old_mode: str, new_mode: str, context: Context) -> Any:
        return SimpleNamespace(
            context=context,
            data={
                "entity_id": "climate.living_temperature",
                "old_state": FakeState(old_mode, {"temperature": 20}),
                "new_state": FakeState(new_mode, {"temperature": 20}),
            },
        )

    original_async_call = hass.services.async_call

    async def publish_coupled_feedback(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
        context: Context | None = None,
    ) -> None:
        if data.get("entity_id") == "switch.living":
            assert context is not None
            old_mode, new_mode = ("off", "heat") if service == "turn_on" else ("heat", "off")
            event = zone_event(old_mode, new_mode, context)
            planner_feedback.append(
                _is_planner_owned_control_feedback(
                    entry_data,
                    {"execution_audit": []},
                    event,
                    datetime.now(UTC),
                    pending_hvac_desired_state=pending,
                )
            )
            pending_conflicts.append(
                _pending_zone_hvac_manual_change_entity_id(
                    entry_data,
                    event,
                    pending,
                )
            )
            unrelated_feedback.append(
                _is_planner_owned_control_feedback(
                    entry_data,
                    {"execution_audit": []},
                    zone_event(
                        old_mode,
                        new_mode,
                        Context(user_id="manual-user"),
                    ),
                    datetime.now(UTC),
                    pending_hvac_desired_state=pending,
                )
            )
            hass.states.values["climate.living_temperature"] = FakeState(
                new_mode,
                {"temperature": 20},
            )
        await original_async_call(domain, service, data, blocking, context)

    hass.services.async_call = publish_coupled_feedback
    adapter.set_coupled_zone_feedback_callback(set_coupled_feedback)

    acquired = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )
    pending["restore_zones"] = acquired.saved_zone_states
    released = asyncio.run(adapter.async_restore({}, acquired.saved_zone_states))

    assert acquired.applied is True
    assert released.applied is True
    assert planner_feedback == [True, True]
    assert pending_conflicts == [None, None]
    assert unrelated_feedback == [False, False]


def test_hvac_pending_manual_override_stops_before_actuator_commands() -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 24})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    adapter.set_manual_override_check(lambda: True)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 21})))

    assert result.applied is False
    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert hass.services.calls == []


def test_hvac_main_and_zone_supersession_share_one_durable_boundary() -> None:
    adapter = DaikinHVACAdapter(FakeHass({}), {})
    persisted: list[tuple[bool, set[str]]] = []

    async def persist_supersessions(
        main_superseded: bool,
        zone_entity_ids: set[str],
    ) -> None:
        persisted.append((main_superseded, set(zone_entity_ids)))

    adapter.set_manual_override_check(lambda: True)
    adapter.set_zone_manual_override_check(lambda: {"climate.manual_zone"})
    adapter.set_manual_supersession_persistence_callback(persist_supersessions)

    asyncio.run(adapter._async_persist_requested_manual_supersessions())
    asyncio.run(adapter._async_persist_requested_manual_supersessions())

    assert persisted == [(True, {"climate.manual_zone"})]


def test_hvac_manual_override_during_automation_disable_aborts_before_zones() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 24}),
            "automation.climate": "on",
            "automation.second": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate", "automation.second"],
        },
    )
    manual_override = False
    supersession_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    async def async_call_with_manual_override(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if domain == "automation" and service == "turn_off":
            manual_override = True

    hass.services.async_call = async_call_with_manual_override
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 21})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert supersession_boundaries == [1]
    assert hass.services.calls[1] == (
        "automation",
        "turn_on",
        {"entity_id": "automation.climate"},
    )
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert hass.states.get("automation.climate").state == "on"
    assert hass.states.get("automation.second").state == "on"
    assert all(call[2].get("entity_id") != "automation.second" for call in hass.services.calls)
    assert all(call[0] != "climate" for call in hass.services.calls)


def test_hvac_subordinate_loops_stop_when_confirmation_publishes_manual_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    zone_hass = FakeHass(
        {
            "switch.zone_one": "off",
            "switch.zone_two": "off",
        }
    )
    zone_adapter = DaikinHVACAdapter(zone_hass, {})
    zone_manual = False

    async def confirm_zone(entity_id: str, expected_state: str) -> bool:
        nonlocal zone_manual
        zone_manual = True
        return True

    monkeypatch.setattr(zone_adapter, "_async_confirm_state", confirm_zone)
    zone_adapter.set_zone_manual_override_check(lambda: {"switch.zone_one"} if zone_manual else set())

    zones_enabled, changed_zones, blocked = asyncio.run(
        zone_adapter._async_enable_zones({"switch.zone_one": "off", "switch.zone_two": "off"})
    )

    assert zones_enabled is False
    assert blocked is None
    assert changed_zones == {"switch.zone_one": "off"}
    assert zone_hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.zone_one"}),
    ]

    automation_hass = FakeHass(
        {
            "automation.one": "on",
            "automation.two": "on",
        }
    )
    automation_adapter = DaikinHVACAdapter(automation_hass, {})
    main_manual = False

    async def confirm_automation(entity_id: str, expected_state: str) -> bool:
        nonlocal main_manual
        main_manual = True
        return True

    monkeypatch.setattr(
        automation_adapter,
        "_async_confirm_state",
        confirm_automation,
    )
    automation_adapter.set_manual_override_check(lambda: main_manual)

    suppression = asyncio.run(
        automation_adapter._async_disable_automations({"automation.one": "on", "automation.two": "on"})
    )

    assert suppression.confirmed is False
    assert suppression.restoration_states == {"automation.one": "on"}
    assert suppression.dispatched
    assert suppression.suppressed_active_automation
    assert automation_hass.services.calls == [
        (
            "automation",
            "turn_off",
            {"entity_id": "automation.one", "stop_actions": True},
        ),
    ]


def test_hvac_manual_override_during_failed_automation_disable_is_persisted_before_rollback() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        },
    )
    manual_override = False
    supersession_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def fail_disable_after_manual_override(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if domain == "automation" and service == "turn_off":
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True
            raise RuntimeError("disable failed after manual change")

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    hass.services.async_call = fail_disable_after_manual_override
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 21})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert supersession_boundaries == [1]
    assert hass.services.calls[1] == (
        "automation",
        "turn_on",
        {"entity_id": "automation.climate"},
    )
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24


def test_hvac_manual_override_during_main_snapshot_flush_stops_mode_command() -> None:
    hass = FakeHass({"climate.daikin": FakeState("off", {"temperature": 20})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    manual_override = False
    persisted_supersessions = 0

    async def persist_main_state(_saved_state: dict[str, Any]) -> None:
        nonlocal manual_override
        hass.states.values["climate.daikin"] = FakeState(
            "cool",
            {"temperature": 24},
        )
        manual_override = True

    async def persist_manual_supersession() -> None:
        nonlocal persisted_supersessions
        persisted_supersessions += 1

    adapter.set_main_state_persistence_callback(persist_main_state)
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 21})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert persisted_supersessions == 1
    assert hass.states.get("climate.daikin").state == "cool"
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert all(call[1] != "set_hvac_mode" for call in hass.services.calls)


def test_hvac_manual_zone_target_is_preserved_while_other_actuators_roll_back() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.manual_zone": FakeState("heat", {"temperature": 22}),
            "climate.other_zone": FakeState("heat", {"temperature": 23}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.manual_zone", "climate.other_zone"],
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        },
    )
    manual_zone_override = False
    persisted_zone_supersessions: list[tuple[set[str], int]] = []
    original_async_call = hass.services.async_call

    async def apply_manual_zone_change(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_zone_override
        await original_async_call(domain, service, data, blocking)
        if (
            domain == "climate"
            and service == "set_temperature"
            and data.get("entity_id") == "climate.manual_zone"
            and data.get("temperature") == 21
        ):
            hass.states.values["climate.manual_zone"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_zone_override = True

    async def persist_zone_supersession(entity_ids: set[str]) -> None:
        persisted_zone_supersessions.append((set(entity_ids), len(hass.services.calls)))

    hass.services.async_call = apply_manual_zone_change
    adapter.set_zone_manual_override_check(lambda: {"climate.manual_zone"} if manual_zone_override else set())
    adapter.set_zone_manual_override_persistence_callback(persist_zone_supersession)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 21,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert persisted_zone_supersessions == [({"climate.manual_zone"}, 3)]
    assert hass.states.get("climate.daikin").attributes["temperature"] == 20
    assert hass.states.get("climate.manual_zone").attributes["temperature"] == 24
    assert hass.states.get("climate.other_zone").attributes["temperature"] == 23
    assert hass.states.get("automation.climate").state == "on"


def test_hvac_zone_changed_during_restore_is_dropped_before_its_command() -> None:
    hass = FakeHass(
        {
            "climate.first_zone": FakeState("heat", {"temperature": 23}),
            "climate.manual_zone": FakeState("heat", {"temperature": 23}),
        }
    )
    adapter = DaikinHVACAdapter(hass, {})
    manual_zone_override = False
    persisted_zone_supersessions: list[set[str]] = []
    original_async_call = hass.services.async_call

    async def change_second_zone_during_first_restore(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_zone_override
        await original_async_call(domain, service, data, blocking)
        if data.get("entity_id") == "climate.first_zone":
            hass.states.values["climate.manual_zone"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_zone_override = True

    async def persist_zone_supersession(entity_ids: set[str]) -> None:
        persisted_zone_supersessions.append(set(entity_ids))

    hass.services.async_call = change_second_zone_during_first_restore
    adapter.set_zone_manual_override_check(lambda: {"climate.manual_zone"} if manual_zone_override else set())
    adapter.set_zone_manual_override_persistence_callback(persist_zone_supersession)

    result = asyncio.run(
        adapter.async_restore(
            {},
            {
                "climate.first_zone": {"target_temperature": 20},
                "climate.manual_zone": {"target_temperature": 21},
            },
        )
    )

    assert result.rollback_succeeded is True
    assert result.saved_zone_states == {}
    assert persisted_zone_supersessions == [{"climate.manual_zone"}]
    assert hass.states.get("climate.first_zone").attributes["temperature"] == 20
    assert hass.states.get("climate.manual_zone").attributes["temperature"] == 24
    assert all(call[2].get("entity_id") != "climate.manual_zone" for call in hass.services.calls)


def test_hvac_zone_changed_after_restore_command_is_not_retained_for_retry(
    monkeypatch: object,
) -> None:
    hass = FakeHass({"climate.manual_zone": FakeState("heat", {"temperature": 23})})
    adapter = DaikinHVACAdapter(hass, {})
    manual_zone_override = False
    persisted_zone_supersessions: list[set[str]] = []
    original_async_call = hass.services.async_call

    async def supersede_restore_command(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_zone_override
        await original_async_call(domain, service, data, blocking)
        hass.states.values["climate.manual_zone"] = FakeState(
            "heat",
            {"temperature": 24},
        )
        manual_zone_override = True

    async def persist_zone_supersession(entity_ids: set[str]) -> None:
        persisted_zone_supersessions.append(set(entity_ids))

    hass.services.async_call = supersede_restore_command
    adapter.set_zone_manual_override_check(lambda: {"climate.manual_zone"} if manual_zone_override else set())
    adapter.set_zone_manual_override_persistence_callback(persist_zone_supersession)
    monkeypatch.setattr(
        hvac_adapter_module,
        "_STATE_CONFIRMATION_TIMEOUT_SECONDS",
        0,
    )
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)

    result = asyncio.run(
        adapter.async_restore(
            {},
            {"climate.manual_zone": {"target_temperature": 20}},
        )
    )

    assert result.rollback_succeeded is True
    assert result.saved_zone_states == {}
    assert persisted_zone_supersessions == [{"climate.manual_zone"}]
    assert hass.states.get("climate.manual_zone").attributes["temperature"] == 24


def test_hvac_zone_supersession_during_main_restore_is_flushed_before_automation() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 23}),
            "switch.manual_zone": "on",
            "automation.climate": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    manual_zone_override = False
    persistence_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def change_zone_during_main_restore(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_zone_override
        await original_async_call(domain, service, data, blocking)
        if data.get("entity_id") == "climate.daikin":
            hass.states.values["switch.manual_zone"] = "off"
            manual_zone_override = True

    async def persist_zone_supersession(_entity_ids: set[str]) -> None:
        persistence_boundaries.append(len(hass.services.calls))

    hass.services.async_call = change_zone_during_main_restore
    adapter.set_zone_manual_override_check(lambda: {"switch.manual_zone"} if manual_zone_override else set())
    adapter.set_zone_manual_override_persistence_callback(persist_zone_supersession)

    result = asyncio.run(
        adapter.async_restore(
            {"automation.climate": "on"},
            {},
            {"hvac_mode": "heat", "target_temperature": 20},
        )
    )

    assert result.rollback_succeeded is True
    assert persistence_boundaries == [1]
    assert hass.services.calls[1] == (
        "automation",
        "turn_on",
        {"entity_id": "automation.climate"},
    )
    assert hass.states.get("switch.manual_zone").state == "off"


def test_hvac_main_supersession_during_zone_restore_is_flushed_before_automation() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone": FakeState("heat", {"temperature": 23}),
            "automation.climate": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    manual_override = False
    persistence_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def change_main_during_zone_restore(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if data.get("entity_id") == "climate.zone":
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True

    async def persist_main_supersession() -> None:
        persistence_boundaries.append(len(hass.services.calls))

    hass.services.async_call = change_main_during_zone_restore
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_main_supersession)

    result = asyncio.run(
        adapter.async_restore(
            {"automation.climate": "on"},
            {"climate.zone": {"target_temperature": 20}},
            {"hvac_mode": "heat", "target_temperature": 20},
        )
    )

    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert persistence_boundaries == [1]
    assert hass.services.calls[1] == (
        "automation",
        "turn_on",
        {"entity_id": "automation.climate"},
    )
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24


def test_hvac_manual_override_during_zone_enable_aborts_before_main() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 24}),
            "switch.zone": "off",
            "switch.second_zone": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["switch.zone", "switch.second_zone"],
        },
    )
    manual_override = False
    supersession_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    async def async_call_with_manual_override(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if data.get("entity_id") == "switch.zone" and service == "turn_on":
            manual_override = True

    hass.services.async_call = async_call_with_manual_override
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 21,
                    "enable_zones": True,
                }
            )
        )
    )

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert hass.states.get("switch.zone").state == "off"
    assert hass.states.get("switch.second_zone").state == "off"
    assert all(call[2].get("entity_id") != "switch.second_zone" for call in hass.services.calls)
    assert all(call[0] != "climate" for call in hass.services.calls)


def test_hvac_manual_override_after_confirmation_preserves_user_target(
    monkeypatch: object,
) -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 20})})
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    manual_override = False
    guard_calls = 0

    async def arm_guard(**kwargs) -> bool:
        nonlocal guard_calls, manual_override
        guard_calls += 1
        if guard_calls == 3:
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True
        return True

    async def reject_confirmation(
        entity_id: str,
        desired_state: dict[str, Any],
    ) -> bool:
        nonlocal manual_override
        hass.states.values["climate.daikin"] = FakeState("heat", {"temperature": 24})
        manual_override = True
        return False

    monkeypatch.setattr(adapter, "_async_arm_scheduler_guard", arm_guard)
    monkeypatch.setattr(
        adapter,
        "_async_confirm_complete_hvac_state",
        reject_confirmation,
    )
    adapter.set_manual_override_check(lambda: manual_override)

    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 21})))

    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert hass.services.calls == [
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.daikin", "temperature": 21},
        )
    ]


def test_hvac_manual_override_during_zone_updates_aborts_retry_and_preserves_main() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone": FakeState("heat", {"temperature": 22}),
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone"],
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        },
    )
    manual_override = False
    supersession_boundaries: list[int] = []
    original_async_call = hass.services.async_call

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    async def async_call_with_manual_override(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_async_call(domain, service, data, blocking)
        if (
            domain == "climate"
            and service == "set_temperature"
            and data.get("entity_id") == "climate.zone"
            and data.get("temperature") == 21
        ):
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True

    hass.services.async_call = async_call_with_manual_override
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 21,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "manual_hvac_override_detected"
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert supersession_boundaries == [3]
    assert hass.services.calls[3] == (
        "climate",
        "set_temperature",
        {"entity_id": "climate.zone", "temperature": 22},
    )
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24
    assert hass.states.get("climate.zone").attributes["temperature"] == 22
    assert hass.states.get("automation.climate").state == "on"
    assert [
        call
        for call in hass.services.calls
        if call[0:2] == ("climate", "set_temperature") and call[2].get("entity_id") == "climate.daikin"
    ] == [
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.daikin", "temperature": 21},
        )
    ]


def test_hvac_zone_climate_restore_retains_unresolved_targets(monkeypatch: object) -> None:
    failed_hass = FakeHass({"climate.failed_zone": FakeState("heat", {"temperature": 23})})
    failed_hass.services.fail_services.add(("climate", "set_temperature"))
    failed = asyncio.run(
        DaikinHVACAdapter(failed_hass, {}).async_restore(
            {},
            {"climate.failed_zone": {"target_temperature": 20}},
        )
    )

    noop_hass = FakeHass({"climate.noop_zone": FakeState("heat", {"temperature": 23})})
    noop_hass.services.noop_entities.add("climate.noop_zone")
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    unconfirmed = asyncio.run(
        DaikinHVACAdapter(noop_hass, {}).async_restore(
            {},
            {"climate.noop_zone": {"target_temperature": 20}},
        )
    )

    assert failed.reason == "hvac_release_failed"
    assert failed.saved_zone_states == {
        "climate.failed_zone": {"target_temperature": 20},
    }
    assert unconfirmed.reason == "hvac_release_failed"
    assert unconfirmed.saved_zone_states == {
        "climate.noop_zone": {"target_temperature": 20},
    }


def test_hvac_zone_climate_snapshot_preserves_temperature_range() -> None:
    hass = FakeHass(
        {
            "climate.zone": FakeState(
                "heat_cool",
                {"target_temp_low": 19, "target_temp_high": 24},
            )
        }
    )

    snapshot = DaikinHVACAdapter(
        hass,
        {CONF_CLIMATE_ZONES: ["climate.zone"]},
    ).takeover_snapshot()

    assert snapshot == (
        {},
        {"climate.zone": {"target_temp_low": 19, "target_temp_high": 24}},
    )


def test_hvac_takeover_targets_main_climate_before_configured_zone_climates() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.living_temperature": FakeState("heat", {"temperature": 21}),
            "switch.living": "off",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["switch.living", "climate.living_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is True
    assert hass.states.get("climate.daikin").attributes["temperature"] == 23
    assert hass.states.get("climate.living_temperature").attributes["temperature"] == 23
    assert hass.services.calls == [
        ("switch", "turn_on", {"entity_id": "switch.living"}),
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.daikin", "temperature": 23},
        ),
        (
            "climate",
            "set_temperature",
            {"entity_id": "climate.living_temperature", "temperature": 23},
        ),
    ]


def test_hvac_zone_only_targeting_fails_closed_without_zone_thermostat() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "switch.living": "off",
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
            CONF_CLIMATE_ZONES: ["switch.living"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "zone_only_preconditioning_requires_climate_zone"
    assert result.rollback_succeeded is True
    assert hass.services.calls == []


def test_hvac_zone_target_waits_for_confirmed_main_target(monkeypatch: object) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone_temperature": FakeState("heat", {"temperature": 20}),
        }
    )
    hass.services.noop_entities.add("climate.daikin")
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.hvac_adapter._STATE_CONFIRMATION_TIMEOUT_SECONDS",
        0.0,
    )
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "hvac_state_confirmation_failed"
    assert all(call[2]["entity_id"] != "climate.zone_temperature" for call in hass.services.calls)


def test_hvac_zone_climate_target_confirmation_failure_fails_closed(
    monkeypatch: object,
) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.first_zone": FakeState("heat", {"temperature": 20}),
            "climate.failed_zone": FakeState("heat", {"temperature": 20}),
        }
    )
    hass.services.noop_entities.add("climate.failed_zone")
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.first_zone", "climate.failed_zone"],
        },
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.hvac_adapter._STATE_CONFIRMATION_TIMEOUT_SECONDS",
        0.0,
    )
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "hvac_state_confirmation_failed"
    assert result.rollback_succeeded is True
    first_zone_calls = [call for call in hass.services.calls if call[2]["entity_id"] == "climate.first_zone"]
    assert first_zone_calls == [
        ("climate", "set_temperature", {"entity_id": "climate.first_zone", "temperature": 23}),
        ("climate", "set_temperature", {"entity_id": "climate.first_zone", "temperature": 20}),
    ]
    assert hass.states.get("climate.first_zone").attributes["temperature"] == 20
    assert hass.states.get("climate.daikin").attributes["temperature"] == 20


def test_legacy_zone_failure_restores_main_target_and_off_mode() -> None:
    hass = FakeHass({
        "climate.daikin": FakeState("heat", {"temperature": 23}),
        "climate.zone_temperature": FakeState("heat", {"temperature": 23}),
    })
    original = hass.services.async_call

    async def preserve_main_attributes(domain, service, data, blocking=False):
        if domain == "climate" and service == "turn_off":
            hass.services.calls.append((domain, service, data))
            current = hass.states.get(data["entity_id"])
            hass.states.values[data["entity_id"]] = FakeState("off", dict(current.attributes))
        else:
            await original(domain, service, data, blocking)

    hass.services.async_call = preserve_main_attributes
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin",
                                      CONF_CLIMATE_ZONES: ["climate.zone_temperature"]})
    pending_main, pending_zones = [], []
    adapter.set_pending_main_restore_callback(lambda state: pending_main.append(dict(state)))
    adapter.set_pending_zone_restore_callback(lambda state: pending_zones.append(dict(state)))
    baseline = {"hvac_mode": "off", "target_temperature": 20,
                "rollback_active_hvac_mode": "cool", "rollback_hvac_mode_changed": True}
    restored, automations, zones, main = asyncio.run(adapter._async_rollback_takeover(
        {}, {"climate.zone_temperature": {"target_temperature": 20}},
        main_entity="climate.daikin", saved_main_state=baseline,
    ))
    assert restored and not automations and not zones and not main
    assert hass.states.get("climate.daikin") == FakeState("off", {"temperature": 20})
    assert hass.states.get("climate.zone_temperature").attributes["temperature"] == 20
    assert ("climate", "set_hvac_mode", {"entity_id": "climate.daikin", "hvac_mode": "cool"}) in hass.services.calls

    assert pending_main[0] == baseline and pending_main[-1] == baseline
    assert pending_zones == [{"climate.zone_temperature": {"target_temperature": 20}}]


@pytest.mark.parametrize("failed_step", ["active_mode", "target", "turn_off"])
def test_hvac_off_restore_attempts_turn_off_after_partial_failure(
    monkeypatch: object,
    failed_step: str,
) -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23})})
    original_call = hass.services.async_call

    async def fail_selected_restore_step(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        selected_failure = (
            (failed_step == "active_mode" and service == "set_hvac_mode" and data.get("hvac_mode") == "cool")
            or (failed_step == "target" and service == "set_temperature" and data.get("temperature") == 20)
            or (failed_step == "turn_off" and service == "turn_off")
        )
        if domain == "climate" and selected_failure:
            hass.services.calls.append((domain, service, data))
            raise RuntimeError("restore step failed")
        if domain == "climate" and service == "turn_off":
            hass.services.calls.append((domain, service, data))
            current = hass.states.get(data["entity_id"])
            hass.states.values[data["entity_id"]] = FakeState(
                "off",
                {} if current is None else dict(current.attributes),
            )
            return
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_selected_restore_step
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.0)
    saved_main_state = {
        "hvac_mode": "off",
        "target_temperature": 20,
        "rollback_hvac_mode_changed": True,
        "rollback_active_hvac_mode": "cool",
    }

    result = asyncio.run(adapter.async_restore({}, {}, saved_main_state))

    assert result.applied is False
    assert result.rollback_succeeded is False
    assert result.saved_main_state == saved_main_state
    turn_off_calls = [call for call in hass.services.calls if call[:2] == ("climate", "turn_off")]
    assert turn_off_calls == [("climate", "turn_off", {"entity_id": "climate.daikin"})]
    assert hass.states.get("climate.daikin").state == ("cool" if failed_step == "turn_off" else "off")


@pytest.mark.parametrize(
    ("manual_step", "expected_call_count"),
    [("active_mode", 1), ("target", 2), ("turn_off", 3)],
)
def test_hvac_off_restore_stops_at_manual_main_supersession(
    manual_step: str,
    expected_call_count: int,
) -> None:
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 23})})
    manual_override = False
    supersession_boundaries: list[int] = []
    original_call = hass.services.async_call

    async def supersede_selected_restore_step(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        nonlocal manual_override
        await original_call(domain, service, data, blocking)
        selected = (
            (manual_step == "active_mode" and service == "set_hvac_mode" and data.get("hvac_mode") == "cool")
            or (manual_step == "target" and service == "set_temperature" and data.get("temperature") == 20)
            or (manual_step == "turn_off" and service == "turn_off")
        )
        if selected:
            hass.states.values["climate.daikin"] = FakeState(
                "heat",
                {"temperature": 24},
            )
            manual_override = True

    async def persist_manual_supersession() -> None:
        supersession_boundaries.append(len(hass.services.calls))

    hass.services.async_call = supersede_selected_restore_step
    adapter = DaikinHVACAdapter(
        hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )
    adapter.set_manual_override_check(lambda: manual_override)
    adapter.set_manual_override_persistence_callback(persist_manual_supersession)
    saved_main_state = {
        "hvac_mode": "off",
        "target_temperature": 20,
        "rollback_hvac_mode_changed": True,
        "rollback_active_hvac_mode": "cool",
    }

    result = asyncio.run(adapter.async_restore({}, {}, saved_main_state))

    assert result.applied is True
    assert result.rollback_succeeded is True
    assert result.saved_main_state == {}
    assert len(hass.services.calls) == expected_call_count
    assert supersession_boundaries == [expected_call_count]
    assert hass.states.get("climate.daikin").state == "heat"
    assert hass.states.get("climate.daikin").attributes["temperature"] == 24


def test_hvac_rollback_retains_main_state_when_last_active_mode_is_unavailable() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("off", {"temperature": 20}),
            "climate.zone_temperature": FakeState("heat", {"temperature": 20}),
        }
    )
    original_call = hass.services.async_call

    async def fail_zone_and_preserve_main_attributes(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if domain == "climate" and service == "set_temperature" and data["entity_id"] == "climate.zone_temperature":
            raise RuntimeError("zone target rejected")
        if domain == "climate" and service == "turn_off" and data["entity_id"] == "climate.daikin":
            hass.services.calls.append((domain, service, data))
            current = hass.states.get("climate.daikin")
            hass.states.values["climate.daikin"] = FakeState(
                "off",
                {} if current is None else dict(current.attributes),
            )
            return
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_zone_and_preserve_main_attributes
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )

    baseline = {"hvac_mode": "off", "target_temperature": 20, "rollback_hvac_mode_changed": True}
    restored, _, _, main = asyncio.run(adapter._async_rollback_takeover(
        {}, {"climate.zone_temperature": {"target_temperature": 20}},
        main_entity="climate.daikin", saved_main_state=baseline,
    ))
    assert not restored and main == baseline
    assert hass.states.get("climate.daikin") == FakeState("off", {"temperature": 20})


def test_hvac_target_change_rejects_unrestorable_main_target_when_zone_sync_disabled() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"current_temperature": 20}),
            "climate.zone_temperature": FakeState("heat", {"temperature": 20}),
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": False,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "main_climate_target_unavailable"
    assert result.rollback_succeeded is True
    assert hass.services.calls == []


@pytest.mark.parametrize("target_attributes", [
    {"current_temperature": 20}, {"target_temp_low": 26, "target_temp_high": 18},
])
def test_hvac_zone_sync_rejects_unrestorable_subordinate_target(target_attributes: dict[str, int]) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone_temperature": FakeState(
                "heat",
                target_attributes,
            ),
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "climate_zone_target_unavailable"
    assert result.rollback_succeeded is True
    assert hass.services.calls == []


def test_hvac_zone_failure_reports_when_main_target_rollback_fails() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone_temperature": FakeState("heat", {"temperature": 20}),
        }
    )
    original_call = hass.services.async_call

    async def fail_zone_and_main_restore(
        domain: str,
        service: str,
        data: dict[str, Any],
        blocking: bool = False,
    ) -> None:
        if (
            domain == "climate"
            and service == "set_temperature"
            and (data["entity_id"] == "climate.zone_temperature" or data.get("temperature") == 20)
        ):
            raise RuntimeError("target service failed")
        await original_call(domain, service, data, blocking)

    hass.services.async_call = fail_zone_and_main_restore
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is False
    assert result.reason == "hvac_acquisition_rollback_failed"
    assert result.rollback_succeeded is False
    assert result.saved_main_state == {
        "hvac_mode": "heat",
        "target_temperature": 20,
    }
    assert hass.states.get("climate.daikin").attributes["temperature"] == 23


def test_hvac_zone_climate_without_target_requires_only_availability() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 20}),
            "climate.zone_temperature": FakeState("heat", {"temperature": 21}),
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.zone_temperature"],
        },
    )

    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "enable_zones": True,
                    "configured_zones_only": True,
                }
            )
        )
    )

    assert result.applied is True
    assert result.reason == "already_in_desired_hvac_state"
    assert hass.services.calls == []


def test_hvac_action_turns_off_climate_and_sets_temperature_range() -> None:
    off_hass = FakeHass({"climate.daikin": "heat", "automation.climate": "off"})
    off_adapter = DaikinHVACAdapter(
        off_hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_AUTOMATIONS: "automation.climate"},
    )
    range_hass = FakeHass(
        {
            "climate.daikin": FakeState(
                "heat",
                {"target_temp_low": 18, "target_temp_high": 26},
            ),
            "automation.climate": "off",
        }
    )
    range_adapter = DaikinHVACAdapter(
        range_hass,
        {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_AUTOMATIONS: ["automation.climate"]},
    )

    off_result = asyncio.run(off_adapter.async_execute(_action({"hvac_mode": "off"})))
    range_result = asyncio.run(
        range_adapter.async_execute(_action({"hvac_mode": "cool", "target_temp_low": 20, "target_temp_high": 24}))
    )

    assert off_result.applied is True
    assert ("climate", "turn_off", {"entity_id": "climate.daikin"}) in off_hass.services.calls
    assert range_result.applied is True
    assert (
        "climate",
        "set_temperature",
        {"entity_id": "climate.daikin", "target_temp_low": 20, "target_temp_high": 24},
    ) in range_hass.services.calls


def test_hvac_already_state_checks_temperature_ranges_and_invalid_numbers() -> None:
    adapter = DaikinHVACAdapter(
        FakeHass({"climate.daikin": FakeState("cool", {"target_temp_low": "bad", "target_temp_high": 24})}),
        {CONF_DAIKIN_CLIMATE: "climate.daikin"},
    )

    result = asyncio.run(
        adapter.async_execute(_action({"hvac_mode": "cool", "target_temp_low": 20, "target_temp_high": 24}))
    )

    assert result.applied is True
    assert result.reason == "hvac_action_applied"


def test_hvac_dispatch_timeout_bounds_failed_compensation(monkeypatch: Any) -> None:
    from custom_components.ha_energy_planner import adapter_helpers

    monkeypatch.setattr(adapter_helpers, "DEVICE_SERVICE_TIMEOUT_SECONDS", 0.005)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19}), "automation.climate": "on"})
    calls: list[str] = []

    async def hung(
        domain: str, service: str, data: dict[str, Any], blocking: bool = False, context: Any = None
    ) -> None:
        calls.append(service)
        if len(calls) == 1:
            hass.states.values[data["entity_id"]] = "off"
        await asyncio.Event().wait()

    hass.services.async_call = hung
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_AUTOMATIONS: "automation.climate",
        },
    )

    async def run() -> Any:
        async with asyncio.timeout(1):
            return await adapter.async_execute(_action({"hvac_mode": "off", "suppress_automations": True}))

    result = asyncio.run(run())
    assert not result.applied
    assert result.rollback_succeeded is False
    assert result.saved_automation_states == {"automation.climate": "on"}
    assert calls == ["turn_off", "turn_on"]


@pytest.mark.parametrize("recovers_during_takeover", [False, True])
def test_off_zone_without_target_is_excluded_through_takeover_and_release(recovers_during_takeover: bool) -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("off", {"temperature": 19}),
            "climate.empty": FakeState("off", {"temperature": None}),
            "climate.valid": FakeState("heat", {"temperature": 20}),
            "switch.zone": "off",
            "automation.climate": "on",
        }
    )
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.empty", "climate.valid", "switch.zone"],
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        },
    )
    # The executor persists this snapshot before making any device calls.
    _, snapshot = adapter.takeover_snapshot()
    assert "climate.empty" not in snapshot
    assert snapshot["climate.valid"] == {"target_temperature": 20}
    # Even if the zone exposes a target during acquisition, this transaction
    # must not touch it because no rollback baseline was persisted for it.
    if recovers_during_takeover:
        hass.states.values["climate.empty"] = FakeState("heat", {"temperature": 18})
    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                    "suppress_automations": True,
                }
            )
        )
    )
    assert not result.applied and result.reason == "climate_zone_target_unavailable"
    assert result.rollback_succeeded and not hass.services.calls
    assert hass.states.get("climate.daikin").state == "off"
    assert hass.states.get("climate.valid").attributes["temperature"] == 20
    assert hass.states.get("switch.zone").state == "off"
    assert hass.states.get("automation.climate").state == "on"
    assert hass.states.get("climate.empty").attributes["temperature"] == (18 if recovers_during_takeover else None)


def test_off_zone_stays_untouched_when_main_command_fails() -> None:
    hass = FakeHass(
        {
            "climate.daikin": FakeState("heat", {"temperature": 19}),
            "climate.empty": FakeState("off", {"temperature": None}),
            "switch.zone": "off",
            "automation.climate": "on",
        }
    )
    hass.services.fail_services.add(("climate", "set_temperature"))
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.daikin",
            CONF_CLIMATE_ZONES: ["climate.empty", "switch.zone"],
            CONF_CLIMATE_AUTOMATIONS: ["automation.climate"],
        },
    )
    result = asyncio.run(
        adapter.async_execute(
            _action(
                {
                    "hvac_mode": "heat",
                    "target_temperature": 23,
                    "enable_zones": True,
                    "configured_zones_only": True,
                    "suppress_automations": True,
                }
            )
        )
    )
    assert not result.applied
    assert result.rollback_succeeded
    assert hass.states.get("automation.climate").state == "on"
    assert hass.states.get("switch.zone").state == "off"
    assert all(call[2]["entity_id"] != "climate.empty" for call in hass.services.calls)


@pytest.mark.parametrize("actuator, requested_mode", [
    ("climate.daikin", "heat"), ("climate.daikin", "cool"), ("switch.living", "heat"),
])
def test_deferred_zone_target_recovery_is_scoped_to_our_command(actuator: str, requested_mode: str) -> None:
    from custom_components.ha_energy_planner.executor import Executor

    zone = "climate.living_temperature"
    entry_data = {
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_CLIMATE_ZONES: ["switch.living", zone],
    }
    hass = FakeHass({
        "climate.daikin": FakeState("off" if actuator == "climate.daikin" else "heat", {"temperature": 20}),
        "switch.living": "on" if actuator == "climate.daikin" else "off",
        zone: FakeState("off", {"temperature": None}),
    })
    adapter = DaikinHVACAdapter(hass, entry_data)
    assert zone not in adapter.takeover_snapshot()[1]
    pending = {
        "enable_zones": True, "configured_zones_only": False,
        "target_temperature": 23, "hvac_mode": requested_mode,
    }
    Executor._configure_pending_hvac_adapter(Executor.__new__(Executor), adapter, pending)
    assert pending["deferred_zone_entities"] == [zone]
    feedback = []
    original_call = hass.services.async_call

    async def publish_recovery(domain, service, data, blocking=False, context=None):
        if data["entity_id"] == actuator and service == "turn_on":
            assert context is not None
            for event_context, attributes, expected in [
                (context, {"temperature": 18}, True),
                (Context(parent_id=context.id), {"temperature": 18}, True),
                (Context(user_id="manual-user"), {"temperature": 18}, False),
                (Context(), {"temperature": 18}, True),
                (Context(parent_id="unrelated-command"), {"temperature": 18}, False),
                (context, {"temperature": 18, "fan_mode": "high"}, False),
                (context, {"temperature": float("nan")}, False),
            ]:
                event = SimpleNamespace(context=event_context, data={
                    "entity_id": zone,
                    "old_state": FakeState("off", {"temperature": None}),
                    "new_state": FakeState("heat", attributes),
                })
                assert _is_planner_owned_control_feedback(
                    entry_data, {"execution_audit": []}, event, datetime.now(UTC),
                    pending_hvac_desired_state=pending,
                ) is expected
                assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) == (
                    None if expected else zone
                )
            event = SimpleNamespace(context=Context(), data={
                "entity_id": zone,
                "old_state": FakeState("off", {"temperature": None}),
                "new_state": FakeState("heat", {"temperature": 20}),
            })
            assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) is None
            feedback.append(event)
            hass.states.values[zone] = FakeState("heat", {"temperature": 18})
        if domain == "climate" and service == "set_hvac_mode" and requested_mode == "cool":
            event = SimpleNamespace(context=Context(), data={
                "entity_id": zone,
                "old_state": hass.states.get(zone),
                "new_state": FakeState("cool", {"temperature": 18}),
            })
            assert _is_planner_owned_control_feedback(
                entry_data, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending,
            )
            assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) is None
            hass.states.values[zone] = event.data["new_state"]
        await original_call(domain, service, data, blocking, context)
        if domain == "climate" and service == "turn_on":
            # Daikin restores heating before the requested cooling command.
            hass.states.values["climate.daikin"] = FakeState("heat", {"temperature": 20})

    hass.services.async_call = publish_recovery
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": requested_mode, "target_temperature": 23,
        "enable_zones": True, "configured_zones_only": False,
    })))
    assert result.applied
    assert hass.states.get("climate.daikin").state == requested_mode
    assert len(feedback) == 1
    assert pending["coupled_zone_feedback_expected"] is None
    # The same event outside the turn-on phase must retain manual protection.
    assert _pending_zone_hvac_manual_change_entity_id(entry_data, feedback[0], pending) == zone
    assert zone not in result.saved_zone_states
    assert not any(data["entity_id"] == zone for _, _, data in hass.services.calls)
    assert hass.states.get(zone).attributes["temperature"] == 18


@pytest.mark.parametrize("change", [
    "user", "parent", "missing_context", "other_zone", "not_deferred",
    "outside_startup", "inactive_mode", "active_target_change", "fan_change",
    "missing_target", "invalid_target", "wrong_actuator", "switch_wrong_mode",
])
def test_unlinked_main_startup_feedback_rejects_unexpected_changes(change: str) -> None:
    zone = "climate.daikin_main_temperature"
    entry_data = {
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_CLIMATE_ZONES: [zone],
    }
    pending = {
        "hvac_mode": "heat", "target_temperature": 24,
        "configured_zones_only": True,
        "deferred_zone_entities": [zone],
        "turn_on_feedback_expected": True,
        "coupled_zone_feedback_expected": {
            "actuator_entity_id": "climate.daikin", "state": "on", "context_id": "planner-command",
        },
    }
    event = SimpleNamespace(context=Context(), data={
        "entity_id": zone,
        "old_state": FakeState("off", {"temperature": None}),
        "new_state": FakeState("heat", {"temperature": 20}),
    })
    if change == "user":
        event.context = Context(user_id="manual-user")
    elif change == "parent":
        event.context = Context(parent_id="another-command")
    elif change == "missing_context":
        event.context = None
    elif change == "other_zone":
        event.data["entity_id"] = "climate.other"
    elif change == "not_deferred":
        pending["deferred_zone_entities"] = []
    elif change == "outside_startup":
        pending["turn_on_feedback_expected"] = False
    elif change == "inactive_mode":
        event.data["new_state"].state = "unavailable"
    elif change == "active_target_change":
        event.data["old_state"] = FakeState("heat", {"temperature": 19})
    elif change == "fan_change":
        event.data["new_state"].attributes["fan_mode"] = "high"
    elif change == "missing_target":
        event.data["new_state"].attributes["temperature"] = None
    elif change == "invalid_target":
        event.data["new_state"].attributes["temperature"] = float("nan")
    elif change == "switch_wrong_mode":
        entry_data[CONF_CLIMATE_ZONES].append("switch.daikin_main")
        pending["coupled_zone_feedback_expected"]["actuator_entity_id"] = "switch.daikin_main"
        event.data["new_state"].state = "cool"
    elif change == "wrong_actuator":
        pending["coupled_zone_feedback_expected"]["actuator_entity_id"] = "climate.other"
    assert not _is_planner_owned_control_feedback(
        entry_data, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending,
    )
    if change == "inactive_mode":
        # Unavailable readback confirms neither the command nor manual intent.
        assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) is None
    elif change != "other_zone":
        assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) == zone


@pytest.mark.parametrize("change", [
    "none", "target", "linked", "user", "parent", "context", "command_context",
    "actuator", "requested_mode", "not_deferred", "not_configured", "old_missing",
    "new_missing", "old_off", "unchanged_mode", "wrong_mode", "fan", "invalid_target",
    "outside_command",
])
def test_deferred_zone_requested_mode_feedback_is_command_scoped(change: str) -> None:
    zone = "climate.daikin_main_temperature"
    entry_data = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: [zone]}
    pending = {
        "hvac_mode": "cool", "configured_zones_only": True,
        "deferred_zone_entities": [zone],
        "coupled_zone_feedback_expected": {
            "actuator_entity_id": "climate.daikin", "state": "cool", "context_id": "mode-command",
        },
    }
    event = SimpleNamespace(context=Context(), data={
        "entity_id": zone,
        "old_state": FakeState("heat", {"temperature": 20}),
        "new_state": FakeState("cool", {"temperature": 20}),
    })
    if change == "target":
        event.data["new_state"].attributes["temperature"] = 19
    elif change == "linked":
        event.context = Context(parent_id="mode-command")
    elif change == "user":
        event.context = Context(user_id="manual-user")
    elif change == "parent":
        event.context = Context(parent_id="unrelated-command")
    elif change == "context":
        event.context = None
    elif change == "command_context":
        pending["coupled_zone_feedback_expected"]["context_id"] = None
    elif change == "actuator":
        pending["coupled_zone_feedback_expected"]["actuator_entity_id"] = "climate.other"
    elif change == "requested_mode":
        pending["hvac_mode"] = "heat"
    elif change == "not_deferred":
        pending["deferred_zone_entities"] = []
    elif change == "not_configured":
        entry_data[CONF_CLIMATE_ZONES] = []
    elif change == "old_missing":
        event.data["old_state"] = None
    elif change == "new_missing":
        event.data["new_state"] = None
    elif change == "old_off":
        event.data["old_state"].state = "off"
    elif change == "unchanged_mode":
        event.data["old_state"].state = "cool"
        event.data["new_state"].attributes["temperature"] = 21
    elif change == "wrong_mode":
        event.data["new_state"].state = "fan_only"
    elif change == "fan":
        event.data["new_state"].attributes["fan_mode"] = "high"
    elif change == "invalid_target":
        event.data["new_state"].attributes["temperature"] = float("nan")
    elif change == "outside_command":
        pending["coupled_zone_feedback_expected"] = None
    accepted = change in {"none", "target", "linked"}
    assert _is_planner_owned_control_feedback(
        entry_data, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending,
    ) is accepted
    if change not in {"not_configured", "old_missing", "new_missing"}:
        assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) == (
            None if accepted else zone
        )


@pytest.mark.parametrize("attributes", [
    {"temperature": None, "min_temp": 22, "max_temp": 26},
    {"temperature": 24, "min_temp": 22, "max_temp": 26},
    {"temperature": 24, "min_temp": None},
])
def test_zone_restore_waits_without_commands_then_restores_original_target(attributes: dict[str, Any]) -> None:
    hass = FakeHass({"climate.zone": FakeState("off", attributes), "automation.climate": "on"})
    adapter = DaikinHVACAdapter(hass, {CONF_CLIMATE_AUTOMATIONS: ["automation.climate"]})
    baseline = {"climate.zone": {"target_temperature": 20.0}}
    for _ in range(2):
        result = asyncio.run(adapter.async_restore({}, baseline))
        assert result.reason == "hvac_zone_restore_pending"
        assert result.saved_zone_states == baseline
        assert result.rollback_succeeded is False
        assert hass.services.calls == []
    # Recovery also works with a fresh adapter using the retained durable baseline.
    hass.states.values["climate.zone"] = FakeState("heat", {"temperature": 24, "min_temp": 16, "max_temp": 30})
    adapter = DaikinHVACAdapter(hass, {CONF_CLIMATE_AUTOMATIONS: ["automation.climate"]})
    result = asyncio.run(adapter.async_restore({}, result.saved_zone_states))
    assert result.applied
    assert result.saved_zone_states == {}
    assert hass.states.get("climate.zone").attributes["temperature"] == 20.0


@pytest.mark.parametrize("blocked_state", [
    FakeState("off", {"temperature": None}),
    FakeState("heat", {"temperature": 24, "max_temp": 10**400}),
], ids=["off", "oversized_bound"])
def test_blocked_zone_does_not_prevent_other_zone_and_automation_restoration(
    monkeypatch: pytest.MonkeyPatch, blocked_state: FakeState,
) -> None:
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    hass = FakeHass({
        "climate.blocked": blocked_state,
        "climate.ready": FakeState("heat", {"temperature": 24}),
        "automation.climate": "off",
    })
    adapter = DaikinHVACAdapter(hass, {CONF_CLIMATE_AUTOMATIONS: ["automation.climate"]})
    result = asyncio.run(adapter.async_restore(
        {"automation.climate": "on"},
        {"climate.blocked": {"target_temperature": 20}, "climate.ready": {"target_temperature": 19}},
    ))
    assert result.saved_zone_states == {"climate.blocked": {"target_temperature": 20}}
    assert hass.states.get("climate.ready").attributes["temperature"] == 19
    assert hass.states.get("automation.climate").state == "on"
    assert not any(data["entity_id"] == "climate.blocked" for _, _, data in hass.services.calls)


def test_pending_zone_restore_preserves_user_supersession_before_deferral() -> None:
    hass = FakeHass({"climate.zone": FakeState("off", {"temperature": None})})
    adapter = DaikinHVACAdapter(hass, {})
    adapter.set_zone_manual_override_check(lambda: {"climate.zone"})
    persisted: list[set[str]] = []

    async def persist(main_superseded: bool, zone_ids: set[str]) -> None:
        persisted.append(set(zone_ids))

    adapter.set_manual_supersession_persistence_callback(persist)
    result = asyncio.run(adapter.async_restore({}, {"climate.zone": {"target_temperature": 20}}))
    assert persisted == [{"climate.zone"}]
    assert result.saved_zone_states == {}
    assert result.rollback_succeeded is True
    assert hass.services.calls == []


@pytest.mark.parametrize(("attributes", "baseline"), [
    ({"temperature": 20, "min_temp": 22, "max_temp": 26}, {"target_temperature": 20}),
    (
        {"target_temp_low": 19, "target_temp_high": 21, "min_temp": 22, "max_temp": 26},
        {"target_temp_low": 19, "target_temp_high": 21},
    ),
])
def test_zone_restore_accepts_observed_baseline_after_bounds_change(
    attributes: dict[str, Any], baseline: dict[str, Any],
) -> None:
    hass = FakeHass({"climate.zone": FakeState("heat", attributes)})
    adapter = DaikinHVACAdapter(hass, {})
    result = asyncio.run(adapter.async_restore({}, {"climate.zone": baseline}))
    assert result.applied
    assert result.rollback_succeeded is True
    assert result.saved_zone_states == {}
    assert hass.services.calls == []


@pytest.mark.parametrize("original_mode", ["heat", "off"])
def test_lifecycle_release_restores_dynamic_zone_bounds_before_closing_damper(original_mode: str) -> None:
    """Reproduce the live 24C head / 20C saved zone restoration dependency."""
    hass = FakeHass({
        "climate.daikin": FakeState("heat", {"temperature": 24}),
        "climate.zone": FakeState("heat", {"temperature": 24, "min_temp": 22, "max_temp": 26}),
        "switch.zone": "on", "automation.schedule": "off",
    })
    original_call = hass.services.async_call

    async def call(domain: str, service: str, data: dict[str, Any], **kwargs: Any) -> None:
        if data["entity_id"] == "climate.zone" and service == "set_temperature":
            main = hass.states.get("climate.daikin")
            assert main.state == "heat"
            assert main.attributes["temperature"] - 2 <= data["temperature"] <= main.attributes["temperature"] + 2
            assert hass.states.get("switch.zone").state == "on"
        before = hass.states.get(data["entity_id"])
        await original_call(domain, service, data, **kwargs)
        if data["entity_id"] == "climate.daikin" and service == "turn_off":
            hass.states.values["climate.daikin"] = FakeState("off", dict(before.attributes))
        if data["entity_id"] == "climate.daikin" and service == "set_temperature":
            zone = hass.states.get("climate.zone")
            zone.attributes.update(min_temp=data["temperature"] - 2, max_temp=data["temperature"] + 2)
        if data["entity_id"] in {"switch.zone", "climate.daikin"} and service == "turn_off":
            if hass.states.get("switch.zone").state == "on":
                assert hass.states.get("climate.zone").attributes["temperature"] == 20
            hass.states.values["climate.zone"] = FakeState("off", {"temperature": None})

    hass.services.async_call = call
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["switch.zone", "climate.zone"],
        CONF_CLIMATE_AUTOMATIONS: ["automation.schedule"],
    })
    result = asyncio.run(adapter.async_restore(
        {"automation.schedule": "on"},
        {"switch.zone": "off", "climate.zone": {"target_temperature": 20}},
        {"hvac_mode": original_mode, "target_temperature": 19},
    ))
    assert result.applied
    assert result.saved_zone_states == result.saved_main_state == {}
    assert hass.states.get("automation.schedule").state == "on"


@pytest.mark.parametrize("rollback", [False, True])
@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
def test_interrupted_zone_supersession_still_shuts_down_main(monkeypatch, rollback, failure) -> None:
    """A failed durable zone supersession must not skip the saved off cleanup."""
    hass = FakeHass({
        "climate.daikin": FakeState("heat", {"temperature": 24}),
        "climate.zone": FakeState("heat", {"temperature": 24}),
    })
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    adapter.set_zone_manual_override_check(
        lambda: {"climate.zone"} if hass.states.get("climate.daikin").attributes.get("temperature") == 20 else set()
    )

    async def persist(main, zones):
        assert zones == {"climate.zone"}
        raise failure("interrupted durable zone supersession")

    adapter.set_manual_supersession_persistence_callback(persist)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main = {"hvac_mode": "off", "target_temperature": 20}
    zones = {"climate.zone": {"target_temperature": 20}}
    with pytest.raises(failure):
        if rollback:
            asyncio.run(adapter._async_rollback_takeover(
                {}, zones, main_entity="climate.daikin", saved_main_state=main,
            ))
        else:
            asyncio.run(adapter.async_restore({}, zones, main))
    assert hass.states.get("climate.daikin").state == "off"
    assert ("climate", "turn_off", {"entity_id": "climate.daikin"}) in hass.services.calls


@pytest.mark.parametrize("failure", [None, "service", "confirmation"])
def test_main_shutdown_zone_feedback_does_not_create_manual_override(failure: str | None, monkeypatch) -> None:
    if failure == "service":
        monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
        monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    from custom_components.ha_energy_planner.executor import Executor

    zone = "climate.living_temperature"
    entry_data = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: [zone]}
    hass = FakeHass({
        "climate.daikin": FakeState("cool", {"temperature": 19}),
        zone: FakeState("cool", {"temperature": 19}),
    })
    adapter = DaikinHVACAdapter(hass, entry_data)
    pending = {"restore_main": {"hvac_mode": "off"}, "restore_zones": {}}
    Executor._configure_pending_hvac_adapter(Executor.__new__(Executor), adapter, pending)
    original_call = hass.services.async_call
    feedback = []

    async def publish_shutdown(domain, service, data, blocking=False, context=None):
        if service == "turn_off" and data["entity_id"] == "climate.daikin":
            assert context is not None
            for event_context, mode, attributes, entity, expected in [
                (context, "off", {"temperature": None}, zone, True),
                (Context(parent_id=context.id), "off", {"temperature": None}, zone, True),
                (Context(), "off", {"temperature": None}, zone, True),
                (Context(), "off", {"temperature": 19}, zone, True),
                (Context(user_id="manual"), "off", {"temperature": None}, zone, False),
                (Context(parent_id="other"), "off", {"temperature": None}, zone, False),
                (Context(), "off", {"temperature": 25}, zone, False),
                (Context(), "off", {"temperature": None, "fan_mode": "high"}, zone, False),
                (Context(), "heat", {"temperature": 19}, zone, False),
                (Context(), "off", {"temperature": None}, "climate.other", False),
            ]:
                event = SimpleNamespace(context=event_context, data={
                    "entity_id": entity,
                    "old_state": FakeState("cool", {"temperature": 19}),
                    "new_state": FakeState(mode, attributes),
                })
                assert _is_planner_owned_control_feedback(
                    entry_data, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending,
                ) is expected
                if entity == zone:
                    assert _pending_zone_hvac_manual_change_entity_id(entry_data, event, pending) == (
                        None if expected else zone
                    )
                if expected:
                    feedback.append(event)
            if failure == "service":
                raise RuntimeError("service failed")
        await original_call(domain, service, data, blocking, context)

    hass.services.async_call = publish_shutdown
    original_confirm = adapter._async_confirm_hvac_state

    async def confirm_shutdown(entity_id, desired):
        if desired.get("hvac_mode") == "off" and pending.get("coupled_zone_feedback_expected") is not None:
            assert pending["coupled_zone_feedback_expected"]["state"] == "off"
            assert _is_planner_owned_control_feedback(
                entry_data, {}, feedback[0], datetime.now(UTC), pending_hvac_desired_state=pending,
            )
            if failure == "confirmation":
                return False
        return await original_confirm(entity_id, desired)

    adapter._async_confirm_hvac_state = confirm_shutdown
    result = asyncio.run(adapter.async_restore({}, {}, {"hvac_mode": "off"}))
    assert result.applied is (failure is None)
    assert feedback
    assert pending["coupled_zone_feedback_expected"] is None
    assert _is_planner_owned_control_feedback(
        entry_data,
        {},
        feedback[0],
        datetime.now(UTC),
        pending_hvac_desired_state=pending,
    ) is (failure != "service")
    assert not _is_planner_owned_control_feedback(
        entry_data,
        {},
        feedback[0],
        datetime.now(UTC) + timedelta(minutes=3),
        pending_hvac_desired_state=pending,
    )


def test_suppression_counts_stopping_a_running_disabled_automation():
    hass = FakeHass({"climate.daikin": "heat", "automation.climate": FakeState("off", {"current": 1})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin",
                                    CONF_CLIMATE_AUTOMATIONS: "automation.climate"})
    result = asyncio.run(adapter.async_execute(_action({"suppress_automations": True})))
    assert result.command_sent is True
    assert result.reason == "hvac_automations_suppressed"


def test_unresolved_zone_keeps_shutdown_recovery_context_and_retries_only_when_actionable(monkeypatch):
    """An October-style partial restore must not become September's zone-only record."""
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main, zone = "climate.main", "climate.zone"
    hass = FakeHass(
        {
            main: FakeState("heat", {"temperature": 24}),
            zone: FakeState("heat", {"temperature": 24, "min_temp": 22, "max_temp": 26}),
        }
    )
    original = hass.services.async_call
    fail_zone = True

    async def coupled_service(domain, service, data, blocking=False, context=None):
        if data["entity_id"] == zone and service == "set_temperature" and fail_zone:
            raise ValueError("vendor payload must never enter the audit")
        await original(domain, service, data, blocking, context)
        if data["entity_id"] == main and service == "set_temperature":
            hass.states.values[zone].attributes.update(min_temp=17, max_temp=21)
        if data["entity_id"] == main and service == "turn_off":
            hass.states.values[main] = FakeState("off", {"temperature": 19})
            hass.states.values[zone] = FakeState("off", {"temperature": None, "min_temp": 17, "max_temp": 21})

    hass.services.async_call = coupled_service
    saved_main = {"hvac_mode": "off", "target_temperature": 19, "rollback_active_hvac_mode": "heat"}
    saved_zone = {zone: {"target_temperature": 20}}
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone]})
    records = []
    adapter.set_command_callback(records.append)
    result = asyncio.run(adapter.async_restore({}, saved_zone, saved_main))
    assert not result.applied and result.saved_zone_states == saved_zone
    assert result.saved_main_state["target_temperature"] == 19
    assert result.saved_main_state["rollback_active_hvac_mode"] == "heat"
    assert result.saved_main_state["zone_recovery_attempted"] is True
    assert hass.states.get(main).state == "off"
    assert any(record.get("failure_category") == "ValueError" for record in records)
    assert "vendor payload" not in repr(records)
    count = len(hass.services.calls)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone]})
    pending = asyncio.run(adapter.async_restore({}, result.saved_zone_states, result.saved_main_state))
    assert pending.reason == "hvac_zone_restore_pending" and len(hass.services.calls) == count
    fail_zone = False
    hass.states.values[main] = FakeState("heat", {"temperature": 19})
    hass.states.values[zone] = FakeState("heat", {"temperature": 19, "min_temp": 17, "max_temp": 21})
    final = asyncio.run(adapter.async_restore({}, pending.saved_zone_states, pending.saved_main_state))
    assert final.applied and not final.saved_main_state and not final.saved_zone_states
    assert hass.states.get(main).state == "off"


def test_unknown_recovery_version_retains_ownership_without_services():
    hass = FakeHass({"climate.main": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.main"})
    baseline = {"recovery_version": 99, "hvac_mode": "heat", "target_temperature": 20}
    result = asyncio.run(adapter.async_restore({}, {"climate.zone": {"target_temperature": 20}}, baseline))
    assert result.reason == "hvac_recovery_version_unknown"
    assert result.saved_main_state == baseline and not hass.services.calls


def test_unexplained_september_zone_change_remains_override_during_settling():
    import json
    from pathlib import Path

    from custom_components.ha_energy_planner.coordinator import _matches_climate_transaction

    evidence = json.loads((Path(__file__).parent / "fixtures/climate/preconditioning_sep_oct_2026.json").read_text())
    item = evidence["override"]
    now = datetime.fromisoformat(item["changed_at"]).astimezone(UTC)
    issued = now - timedelta(seconds=30)
    command = {
        "entity_id": "climate.zone",
        "service": "set_temperature",
        "context_id": "our-command",
        "requested": {"temperature": 24},
        "issued_at": issued,
        "deadline": issued + timedelta(minutes=2),
    }
    event = SimpleNamespace(
        context=Context(),
        data={
            "entity_id": "climate.zone",
            "old_state": FakeState("heat", {"temperature": item["old_target"]}),
            "new_state": FakeState("heat", {"temperature": item["new_target"]}),
        },
    )
    entry = {CONF_DAIKIN_CLIMATE: "climate.main", CONF_CLIMATE_ZONES: ["climate.zone"]}
    assert not _matches_climate_transaction(entry, [command], event, now)
    event.data["new_state"].attributes["temperature"] = 24
    assert _matches_climate_transaction(entry, [command], event, now)
    event.context = Context(user_id="user")
    assert not _matches_climate_transaction(entry, [command], event, now)
    event.context = Context()
    assert not _matches_climate_transaction(entry, [command], event, issued + timedelta(minutes=2))
    assert not _matches_climate_transaction(entry, [{**command, "deadline": "unknown"}], event, now)
    event.data["new_state"] = None
    assert not _matches_climate_transaction(entry, [command], event, now)


@pytest.mark.parametrize(
    "previous,head,observed,expected",
    [(20, 24, 22, True), (24, 19, 21, True), (24, 24, 22, False), (20, 24, 23, False), (20, None, 22, False)],
)
def test_main_target_coupling_matches_only_the_required_dynamic_clamp(previous, head, observed, expected):
    from custom_components.ha_energy_planner.coordinator import _matches_climate_transaction

    now = datetime.now(UTC)
    entry = {CONF_DAIKIN_CLIMATE: "climate.main", CONF_CLIMATE_ZONES: ["climate.zone"]}
    command = {
        "entity_id": "climate.main",
        "service": "set_temperature",
        "context_id": "our-command",
        "requested": {"temperature": head},
        "issued_at": now,
        "deadline": now + timedelta(minutes=2),
    }
    event = SimpleNamespace(
        context=Context(),
        data={
            "entity_id": "climate.zone",
            "old_state": FakeState("heat", {"temperature": previous}),
            "new_state": FakeState("heat", {"temperature": observed}),
        },
    )
    assert _matches_climate_transaction(entry, [command], event, now) is expected
    event.data["new_state"].attributes["fan_mode"] = "high"
    assert not _matches_climate_transaction(entry, [command], event, now)
    event.data["new_state"].attributes.pop("fan_mode")
    event.data["entity_id"] = "climate.unrelated"
    assert not _matches_climate_transaction(entry, [command], event, now)


@pytest.mark.parametrize("manual_check", [4, 8])
def test_zone_bound_wait_honors_manual_supersession_and_delayed_bounds(monkeypatch, manual_check):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.1)
    hass = FakeHass({"climate.zone": FakeState("heat", {"temperature": 24, "min_temp": 22, "max_temp": 26})})
    adapter = DaikinHVACAdapter(hass, {})
    checks = 0

    def manual():
        nonlocal checks
        checks += 1
        return {"climate.zone"} if checks >= manual_check else set()

    adapter.set_zone_manual_override_check(manual)
    assert asyncio.run(adapter._async_restore_zone_states({"climate.zone": {"target_temperature": 20}})) == (True, {})
    assert not hass.services.calls and hass.states.get("climate.zone").attributes["temperature"] == 24
    adapter.set_zone_manual_override_check(lambda: set())

    async def delayed_bounds():
        asyncio.get_running_loop().call_later(
            0.01, hass.states.get("climate.zone").attributes.update, {"min_temp": 17, "max_temp": 21}
        )
        return await adapter._async_restore_zone_states({"climate.zone": {"target_temperature": 20}})

    assert asyncio.run(delayed_bounds()) == (True, {})
    assert hass.states.get("climate.zone").attributes["temperature"] == 20


@pytest.mark.parametrize("failure", [asyncio.CancelledError, OSError])
@pytest.mark.parametrize("owned_baseline", [False, True])
def test_acquisition_interruption_restores_original_main_baseline(monkeypatch, failure, owned_baseline):
    """Cancellation or persistence failure cannot strand the original off head."""
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    hass = FakeHass({"climate.daikin": FakeState("heat" if owned_baseline else "off", {"temperature": 24})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    audit = []
    adapter.set_command_callback(audit.append)
    if owned_baseline:
        adapter.set_abort_main_state({"hvac_mode": "off", "target_temperature": 19})

    async def interrupted(action, saved_automation_states):
        hass.states.values["climate.daikin"] = FakeState("heat", {"temperature": 24})
        raise failure("private exception details")

    monkeypatch.setattr(adapter, "_async_execute", interrupted)
    with pytest.raises(failure):
        asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 24})))
    assert hass.states.get("climate.daikin").state == "off"
    if owned_baseline:
        assert ("climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 19}) in hass.services.calls
    assert audit[0]["stage"] == "acquisition_failed"
    assert audit[0]["failure_category"] == failure.__name__
    assert "private exception" not in repr(audit)


def test_repeated_shutdown_restore_keeps_schedule_with_hidden_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    hass = FakeHass({"climate.daikin": FakeState("off", {"temperature": 19}),
                     "climate.zone": "off", "automation.schedule": "off"})
    monkeypatch.setattr(hass, "state", CoreState.stopping, raising=False)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    main = {"hvac_mode": "off", "target_temperature": 19, "zone_recovery_attempted": True}
    schedules = {"automation.schedule": "on"}
    result = asyncio.run(adapter.async_restore(schedules, {"climate.zone": {"target_temperature": 20}}, main))
    assert result.saved_automation_states == schedules
    retry = asyncio.run(adapter.async_restore(
        result.saved_automation_states, result.saved_zone_states, result.saved_main_state,
    ))
    assert retry.saved_automation_states == schedules
    assert retry.saved_zone_states == result.saved_zone_states
    assert hass.services.calls == [("automation", "turn_on", {"entity_id": "automation.schedule"})]


@pytest.mark.parametrize(("automation_state", "pending_off"), [("on", False), ("off", False), ("on", True)])
def test_deferred_zone_recovery_restores_only_unfinished_automation(automation_state, pending_off):
    """A hidden zone target never justifies repeating main power or scheduler work."""
    hass = FakeHass(
        {
            "climate.daikin": FakeState("off", {"temperature": 19}),
            "climate.zone": FakeState("off", {"temperature": None}),
            "automation.schedule": automation_state,
        }
    )
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    if pending_off:
        adapter.set_zone_control_context({}, {HVAC_PENDING_AUTOMATION_OFF: "automation.schedule"})
    audit = []
    adapter.set_command_callback(audit.append)
    main = {"hvac_mode": "off", "target_temperature": 19, "zone_recovery_attempted": True, "recovery_version": 1}
    result = asyncio.run(
        adapter.async_restore({"automation.schedule": "on"}, {"climate.zone": {"target_temperature": 20}}, main)
    )
    assert not result.applied and result.saved_zone_states
    assert result.saved_main_state == main and result.saved_automation_states == {}
    expected = [("automation", "turn_on", {"entity_id": "automation.schedule"})]
    assert hass.services.calls == (expected if automation_state == "off" or pending_off else [])
    assert audit[0]["stage"] == "zone_bounds_pending"
    assert audit[0]["failure_category"] == "ZoneTargetOrBoundsUnavailable"
    assert audit[0]["observed"]["hvac_mode"] == "off"
    hass.services.calls.clear()
    unavailable = asyncio.run(adapter.async_restore({}, {"climate.absent": {"target_temperature": 20}}, main))
    assert unavailable.saved_zone_states and not hass.services.calls
    assert audit[-1]["observed"] == {}


@pytest.mark.parametrize("domain", ["switch", "input_boolean"])
@pytest.mark.parametrize("service", ["turn_on", "turn_off"])
def test_exact_zone_actuator_command_feedback_preserves_planner_ownership(domain, service):
    """Configured zone actuators use on/off states, unlike climate remembered modes."""
    from custom_components.ha_energy_planner.executor import Executor

    entity = f"{domain}.zone"
    previous, observed = ("off", "on") if service == "turn_on" else ("on", "off")
    hass = FakeHass({entity: previous})
    entry = {CONF_CLIMATE_ZONES: [entity]}
    adapter = DaikinHVACAdapter(hass, entry)
    executor = Executor.__new__(Executor)
    pending = {}
    executor._configure_pending_hvac_adapter(adapter, pending)
    asyncio.run(adapter._async_command(hass, domain, service, {"entity_id": entity}, blocking=True))
    event = SimpleNamespace(
        context=Context(),
        data={"entity_id": entity, "old_state": FakeState(previous), "new_state": FakeState(observed)},
    )
    assert _is_planner_owned_control_feedback(entry, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending)
    event.context = Context(user_id="human")
    assert not _is_planner_owned_control_feedback(
        entry, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending
    )
    event.context = Context()
    event.data["new_state"] = FakeState(previous)
    assert not _is_planner_owned_control_feedback(
        entry, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending
    )


@pytest.mark.parametrize("head_mode", ["heat", "cool", "off"])
def test_coupled_zone_switch_cannot_authorize_an_arbitrary_active_mode(head_mode):
    """A damper wake is scoped to captured mode evidence, including cooling requests."""
    from custom_components.ha_energy_planner.executor import Executor

    entity, zone = "switch.living", "climate.living_temperature"
    entry = {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: [entity, zone]}
    hass = FakeHass(
        {
            entity: "off",
            "climate.daikin": FakeState(head_mode, {"temperature": 20}),
            zone: FakeState("off", {"temperature": None, "min_temp": 18, "max_temp": 22}),
        }
    )
    adapter = DaikinHVACAdapter(hass, entry)
    executor = Executor.__new__(Executor)
    pending = {"hvac_mode": "cool"}
    executor._configure_pending_hvac_adapter(adapter, pending)
    asyncio.run(adapter._async_command(hass, "switch", "turn_on", {"entity_id": entity}, blocking=True))
    expected = head_mode if head_mode != "off" else "cool"
    event = SimpleNamespace(
        context=Context(),
        data={
            "entity_id": zone,
            "old_state": FakeState("off", {"temperature": None}),
            "new_state": FakeState(expected, {"temperature": 20}),
        },
    )
    assert _is_planner_owned_control_feedback(entry, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending)
    event.data["new_state"].state = "cool" if expected == "heat" else "heat"
    assert not _is_planner_owned_control_feedback(
        entry, {}, event, datetime.now(UTC), pending_hvac_desired_state=pending
    )


@pytest.mark.parametrize("damper_state", ["unavailable", "on", "off"])
def test_mixed_pending_recovery_never_restarts_confirmed_off_head(monkeypatch, damper_state):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main, zone, damper = "climate.main", "climate.zone", "switch.zone"
    hass = FakeHass(
        {
            main: FakeState("off", {"temperature": 19}),
            zone: FakeState("off", {"temperature": None}),
            damper: damper_state,
        }
    )
    if damper_state == "unavailable":
        hass.services.noop_entities.add(damper)
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone, damper]})
    baseline = {
        "hvac_mode": "off",
        "target_temperature": 19,
        "rollback_active_hvac_mode": "heat",
        "zone_recovery_attempted": True,
        "recovery_version": 1,
    }
    zones = {zone: {"target_temperature": 20}, damper: "off"}
    for _ in range(2):
        result = asyncio.run(adapter.async_restore({}, zones, baseline))
        assert result.saved_main_state == baseline
        assert result.saved_zone_states == (
            {zone: zones[zone], damper: "off"} if damper_state == "unavailable" else {zone: zones[zone]}
        )
        assert hass.states.get(main).state == "off"
        assert all(call[2]["entity_id"] == damper for call in hass.services.calls)
        zones = result.saved_zone_states
    assert len(hass.services.calls) == (1 if damper_state == "on" else 0)


@pytest.mark.parametrize("guard", [False, True])
def test_deferred_recovery_keeps_unavailable_automations_during_partial_progress(guard):
    hass = FakeHass(
        {
            "climate.main": "off",
            "climate.zone": FakeState("off", {"temperature": None}),
            "automation.absent": "unavailable",
            "automation.ready": "off",
        }
    )
    data = {CONF_DAIKIN_CLIMATE: "climate.main"}
    if guard:
        data[CONF_CLIMATE_CHANGE_FROM_SCHEDULER] = "input_boolean.absent"
        data[CONF_CLIMATE_SCHEDULER_GUARD_TIMER] = "timer.absent"
    adapter = DaikinHVACAdapter(hass, data)
    automations = {"automation.absent": "on", "automation.ready": "on"}
    baseline = {"hvac_mode": "off", "zone_recovery_attempted": True}
    result = asyncio.run(adapter.async_restore(automations, {"climate.zone": {"target_temperature": 20}}, baseline))
    assert result.saved_automation_states == (automations if guard else {"automation.absent": "on"})
    assert result.saved_main_state["hvac_mode"] == "off"
    assert not any(call[0] == "climate" for call in hass.services.calls)


def test_confirmed_damper_recovery_clears_finished_main_context_without_commands():
    hass = FakeHass({"climate.main": "off", "switch.zone": "off"})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.main"})
    result = asyncio.run(
        adapter.async_restore({}, {"switch.zone": "off"}, {"hvac_mode": "off", "zone_recovery_attempted": True})
    )
    assert result.applied and result.rollback_succeeded
    assert not result.saved_main_state and not result.saved_zone_states and not hass.services.calls


@pytest.mark.parametrize("failure", [asyncio.CancelledError, OSError])
@pytest.mark.parametrize("manual", [False, True])
def test_interrupted_command_shutdown_is_independent_of_failed_guard(monkeypatch, failure, manual):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    hass = FakeHass({"climate.main": FakeState("off", {"temperature": 19})})
    adapter = DaikinHVACAdapter(
        hass,
        {
            CONF_DAIKIN_CLIMATE: "climate.main",
            CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.missing",
            CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.missing",
        },
    )
    adapter.set_manual_override_check(lambda: manual)

    async def interrupted(action, saved_automation_states):
        hass.states.values["climate.main"] = FakeState("heat", {"temperature": 24})
        raise failure("sanitized failure")

    monkeypatch.setattr(adapter, "_async_execute", interrupted)
    with pytest.raises(failure):
        asyncio.run(adapter.async_execute(_action({"hvac_mode": "heat", "target_temperature": 24})))
    assert hass.states.get("climate.main").state == ("heat" if manual else "off")


def test_acquisition_rollback_shutdown_marker_survives_and_avoids_a_second_wake(monkeypatch):
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction

    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main, zone = "climate.main", "climate.zone"
    hass = FakeHass(
        {
            main: FakeState("heat", {"temperature": 24}),
            zone: FakeState("heat", {"temperature": 24, "min_temp": 17, "max_temp": 26}),
        }
    )
    original = hass.services.async_call

    async def restore(domain, service, data, blocking=False, context=None):
        if data["entity_id"] == zone:
            raise ValueError("zone restoration failed")
        await original(domain, service, data, blocking, context)
        if service == "turn_off":
            hass.states.values[main] = FakeState("off", {"temperature": 19})
            hass.states.values[zone] = FakeState("off", {"temperature": None})

    hass.services.async_call = restore
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone]})
    baseline = {"hvac_mode": "off", "target_temperature": 19, "rollback_active_hvac_mode": "heat"}
    zones = {zone: {"target_temperature": 20}}
    rolled_back, automations, pending_zones, pending_main = asyncio.run(
        adapter._async_rollback_takeover({}, zones, main_entity=main, saved_main_state=baseline)
    )
    assert not rolled_back and pending_main["zone_recovery_attempted"] is True
    previous = {"hvac_control": {"main_state": baseline, "zone_states": zones}}
    transaction = HVACOwnershipTransaction(previous, datetime.now(UTC))
    failed = HVACCommandResult(
        False,
        "hvac_acquisition_rollback_failed",
        {},
        {},
        automations,
        rollback_succeeded=False,
        saved_zone_states=pending_zones,
        saved_main_state=pending_main,
    )
    ownership = transaction.complete(
        failed, previous, {}, main_state_superseded=False, superseded_zone_entity_ids=set()
    )
    pending_main = ownership["hvac_control"]["main_state"]
    assert pending_main["zone_recovery_attempted"] is True
    count = len(hass.services.calls)
    result = asyncio.run(adapter.async_restore({}, pending_zones, pending_main))
    assert result.saved_zone_states == zones and len(hass.services.calls) == count


@pytest.mark.parametrize(
    "head,previous,observed,expected",
    [(22, 24, 22, False), (24, 20, 24, False), (19, 24, 21, True), (24, 20, 22, True), (22, 24, None, False)],
)
def test_head_command_only_authorizes_required_zone_clamps(head, previous, observed, expected):
    from custom_components.ha_energy_planner.coordinator import _matches_climate_transaction

    now = datetime.now(UTC)
    event = SimpleNamespace(
        context=Context(),
        data={
            "entity_id": "climate.zone",
            "old_state": FakeState("heat", {"temperature": previous}),
            "new_state": FakeState("heat", {"temperature": observed}),
        },
    )
    command = {
        "entity_id": "climate.main",
        "service": "set_temperature",
        "requested": {"temperature": head},
        "context_id": "planner",
        "issued_at": now,
        "deadline": now + timedelta(minutes=2),
    }
    assert (
        _matches_climate_transaction(
            {CONF_DAIKIN_CLIMATE: "climate.main", CONF_CLIMATE_ZONES: ["climate.zone"]}, [command], event, now
        )
        is expected
    )


@pytest.mark.parametrize("attempted,mode_restored", [(False, False), (True, False), (True, True)])
def test_recovery_does_not_wake_head_when_all_dependent_targets_are_already_confirmed(
    monkeypatch, attempted, mode_restored
):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main, zone = "climate.main", "climate.zone"
    hass = FakeHass(
        {
            main: FakeState("off", {"temperature": 19}),
            zone: FakeState("off", {"temperature": 20, "min_temp": 17, "max_temp": 21}),
        }
    )
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone]})
    baseline = {
        "hvac_mode": "off",
        "target_temperature": 19,
        "rollback_active_hvac_mode": "heat",
        "zone_recovery_attempted": attempted,
        "recovery_version": 1,
        "rollback_hvac_mode_changed": mode_restored,
    }
    result = asyncio.run(adapter.async_restore({}, {zone: {"target_temperature": 20}}, baseline))
    assert result.applied and not result.saved_main_state and not result.saved_zone_states
    assert not hass.services.calls


def test_matching_zone_target_is_not_discarded_before_a_dependent_main_target_change(monkeypatch):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    main, zone = "climate.main", "climate.zone"
    hass = FakeHass(
        {
            main: FakeState("heat", {"temperature": 19}),
            zone: FakeState("heat", {"temperature": 20, "min_temp": 17, "max_temp": 21}),
        }
    )
    original = hass.services.async_call

    async def restore(domain, service, data, blocking=False, context=None):
        await original(domain, service, data, blocking, context)
        if data["entity_id"] == main and service == "set_temperature":
            hass.states.values[zone] = FakeState("heat", {"temperature": 22, "min_temp": 22, "max_temp": 26})

    hass.services.async_call = restore
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: main, CONF_CLIMATE_ZONES: [zone]})
    saved_zone = {zone: {"target_temperature": 20}}
    baseline = {"hvac_mode": "heat", "target_temperature": 24}
    result = asyncio.run(adapter.async_restore({}, saved_zone, baseline))
    assert not result.rollback_succeeded and result.saved_zone_states == saved_zone
    assert result.saved_main_state["target_temperature"] == 24


def _short_reconciliation(monkeypatch):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0.12)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_REFRESH_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_POLL_SECONDS", 0.001)


@pytest.mark.parametrize("timeout", [False, True])
def test_pending_mode_refresh_continues_to_target_once_without_duplicate_writes(monkeypatch, timeout):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    events, persisted, refreshes = [], [], []
    original = hass.services.async_call

    async def save(record):
        persisted.append(None if record is None else dict(record))

    async def dispatch(domain, service, data, **kwargs):
        if service == "set_hvac_mode":
            assert persisted[-1]["requested"] == {"hvac_mode": "cool"}
            hass.services.calls.append((domain, service, data))
            if timeout:
                raise TimeoutError
        else:
            assert hass.states.get("climate.daikin").state == "cool"
            await original(domain, service, data, **kwargs)

    async def refresh(_hass, entity):
        refreshes.append(entity)
        hass.states.values[entity] = FakeState("cool", {"temperature": 24})

    adapter.set_command_callback(events.append)
    adapter.set_confirmation_persistence_callback(save)
    hass.services.async_call = dispatch
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", refresh)
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19})))
    assert result.applied
    assert refreshes == ["climate.daikin"]
    assert [call[1] for call in hass.services.calls] == ["set_hvac_mode", "set_temperature"]
    assert any(event["stage"] == "readback_pending" for event in events)
    assert persisted[-1] is None
    assert hass.states.get("climate.daikin") == FakeState("cool", {"temperature": 19})


@pytest.mark.parametrize("refresh_failure", [False, True])
def test_pending_confirmation_expires_once_and_cancels_slow_refresh(monkeypatch, refresh_failure):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    hass.services.noop_entities.add("climate.daikin")
    events, closed = [], []

    async def refresh(_hass, entity):
        if refresh_failure:
            raise RuntimeError("offline")
        try:
            await asyncio.sleep(10)
        finally:
            closed.append(True)

    adapter.set_command_callback(events.append)
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", refresh)
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))
    assert not result.applied and result.rollback_succeeded
    assert len(hass.services.calls) == 1
    assert [event["stage"] for event in events].count("readback_pending") == 1
    assert any(event["stage"] == "readback_failed" for event in events)
    assert bool(closed) is not refresh_failure


def test_pending_readback_stops_for_manual_override_and_preserves_target(monkeypatch):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    hass.services.noop_entities.add("climate.daikin")
    manual = False

    async def refresh(_hass, entity):
        nonlocal manual
        manual = True
        hass.states.values[entity] = FakeState("heat", {"temperature": 25})

    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", refresh)
    adapter.set_manual_override_check(lambda: manual)
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool"})))
    assert result.reason == "manual_hvac_override_detected"
    assert hass.states.get("climate.daikin").attributes["temperature"] == 25
    assert len(hass.services.calls) == 1


@pytest.mark.parametrize("service,requested,observed", [
    ("set_hvac_mode", {"hvac_mode": "cool"}, FakeState("cool", {"temperature": 24})),
    ("set_temperature", {"temperature": 24}, FakeState("heat", {"temperature": 24})),
    ("turn_on", {}, FakeState("heat", {"temperature": 19})),
    ("turn_off", {}, FakeState("off", {"temperature": 19})),
])
def test_reload_reconciles_original_command_before_restoration(monkeypatch, service, requested, observed):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("unknown", {})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    issued = datetime.now(UTC) - timedelta(seconds=0.04)
    record = {"entity_id": "climate.daikin", "domain": "climate", "service": service,
              "context_id": "original", "requested": requested,
              "issued_at": issued.isoformat(), "deadline": (issued + timedelta(seconds=0.12)).isoformat()}
    persisted = []

    async def save(value):
        persisted.append(value)

    async def refresh(_hass, entity):
        assert hass.services.calls == []
        hass.states.values[entity] = observed

    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", refresh)
    adapter.set_confirmation_persistence_callback(save, record)
    result = asyncio.run(adapter.async_restore({}, {}, {"hvac_mode": "heat", "target_temperature": 19}))
    assert result.applied
    assert persisted[-1] is None
    assert not any(call[1] == service and call[2] == {"entity_id": "climate.daikin", **requested}
                   for call in hass.services.calls)
    assert hass.states.get("climate.daikin") == FakeState("heat", {"temperature": 19})


def test_uncertain_nonclimate_timeout_remains_a_service_failure():
    hass = FakeHass({"switch.zone": "off"})
    adapter = DaikinHVACAdapter(hass, {})

    async def timeout(*args, **kwargs):
        raise TimeoutError

    hass.services.async_call = timeout
    with pytest.raises(TimeoutError):
        asyncio.run(adapter._async_command(hass, "switch", "turn_on", {"entity_id": "switch.zone"}))


@pytest.mark.parametrize("service,initial,desired,user_state", [
    ("turn_on", FakeState("off", {"temperature": 19}), {"hvac_mode": "heat"},
     FakeState("heat", {"temperature": 25})),
    ("set_hvac_mode", FakeState("heat", {"temperature": 19}), {"hvac_mode": "cool"},
     FakeState("heat", {"temperature": 25})),
    ("set_temperature", FakeState("heat", {"temperature": 19}), {"target_temperature": 21},
     FakeState("heat", {"temperature": 25})),
    ("set_temperature", FakeState("heat_cool", {"target_temp_low": 18, "target_temp_high": 24}),
     {"target_temp_low": 19, "target_temp_high": 23},
     FakeState("heat_cool", {"target_temp_low": 20, "target_temp_high": 26})),
])
@pytest.mark.parametrize("queued", [False, True])
def test_review_manual_change_during_intent_flush_prevents_dispatch(service, initial, desired, user_state, queued):
    hass = FakeHass({"climate.daikin": initial})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    manual = False
    events = []
    adapter.set_command_callback(events.append)

    def supersede():
        nonlocal manual
        manual = True
        hass.states.values["climate.daikin"] = user_state

    async def save(record):
        if record is not None:
            assert record["service"] == service
            if queued:
                asyncio.get_running_loop().call_soon(supersede)
            else:
                supersede()

    adapter.set_manual_override_check(lambda: manual)
    adapter.set_confirmation_persistence_callback(save)
    result = asyncio.run(adapter.async_execute(_action(desired)))
    assert result.reason == "manual_hvac_override_detected"
    assert hass.states.get("climate.daikin") == user_state
    assert not hass.services.calls
    assert not events
    assert adapter._recovery_confirmation is None


def test_review_zone_override_cannot_confirm_an_unapplied_main_shutdown(monkeypatch):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("cool", {"temperature": 24})})
    hass.services.noop_entities.add("climate.daikin")
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    adapter.set_zone_manual_override_check(lambda: {"climate.zone"})
    restored = asyncio.run(adapter._async_restore_main_state_preserving_manual("climate.daikin", {"hvac_mode": "off"}))
    assert not restored
    assert hass.states.get("climate.daikin").state == "cool"


@pytest.mark.parametrize("manual", ["main", "other_zone", "self_zone"])
def test_review_zone_restoration_respects_only_its_own_supersession(monkeypatch, manual):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("cool", {"temperature": 25}),
                     "climate.zone": FakeState("cool", {"temperature": 24})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin"})
    zones = {"climate.other"} if manual == "other_zone" else set()
    adapter.set_manual_override_check(lambda: manual == "main")
    adapter.set_zone_manual_override_check(lambda: zones)

    async def save(record):
        if record is not None and manual == "self_zone":
            zones.add("climate.zone")
            hass.states.values["climate.zone"] = FakeState("cool", {"temperature": 25})

    async def dispatch(domain, service, data, **kwargs):
        hass.services.calls.append((domain, service, data))
        asyncio.get_running_loop().call_later(
            0.02, hass.states.values.__setitem__, "climate.zone", FakeState("cool", {"temperature": 20}),
        )

    adapter.set_confirmation_persistence_callback(save)
    hass.services.async_call = dispatch

    async def run():
        result = await adapter._async_restore_zone_states({"climate.zone": {"target_temperature": 20}})
        await asyncio.sleep(0.03)
        return result

    assert asyncio.run(run()) == (True, {})
    assert hass.states.get("climate.zone").attributes["temperature"] == (25 if manual == "self_zone" else 20)
    assert hass.states.get("climate.daikin").attributes["temperature"] == 25
    assert bool(hass.services.calls) is (manual != "self_zone")


def test_review_multiple_zones_never_replace_an_unconfirmed_command(monkeypatch):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("cool", {"temperature": 23}),
                     "climate.first": FakeState("cool", {"temperature": 20}),
                     "climate.second": FakeState("cool", {"temperature": 20})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin",
                                      CONF_CLIMATE_ZONES: ["climate.first", "climate.second"]})
    pending = []
    original = hass.services.async_call

    async def save(record):
        pending.append(record)

    async def dispatch(domain, service, data, **kwargs):
        if data["entity_id"] == "climate.first":
            hass.services.calls.append((domain, service, data))
            asyncio.get_running_loop().call_later(
                0.06, hass.states.values.__setitem__, "climate.first", FakeState("cool", {"temperature": 23}),
            )
        else:
            assert hass.states.get("climate.first").attributes["temperature"] == 23
            await original(domain, service, data, **kwargs)

    adapter.set_confirmation_persistence_callback(save)
    hass.services.async_call = dispatch

    async def run():
        task = asyncio.create_task(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 23,
                                                                 "enable_zones": True, "configured_zones_only": True})))
        try:
            await asyncio.sleep(0.025)
            assert pending[-1]["entity_id"] == "climate.first"
            assert [call[2]["entity_id"] for call in hass.services.calls] == ["climate.first"]
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    assert asyncio.run(run()).applied
    assert pending[-1] is None
    assert len(hass.services.calls) == 2


def test_review_manual_zone_change_settles_main_intent_before_rollback(monkeypatch):
    _short_reconciliation(monkeypatch)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 19}),
                     "climate.zone": FakeState("heat", {"temperature": 20})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]})
    zones = set()
    adapter.set_zone_manual_override_check(lambda: zones)
    original = hass.services.async_call

    def supersede_zone():
        zones.add("climate.zone")
        hass.states.values["climate.zone"] = FakeState("heat", {"temperature": 25})

    async def dispatch(domain, service, data, **kwargs):
        if service == "set_hvac_mode" and data["hvac_mode"] == "cool":
            hass.services.calls.append((domain, service, data))
            loop = asyncio.get_running_loop()
            loop.call_later(0.02, supersede_zone)
            loop.call_later(0.06, hass.states.values.__setitem__, "climate.daikin",
                            FakeState("cool", {"temperature": 24}))
        else:
            await original(domain, service, data, **kwargs)

    hass.services.async_call = dispatch

    async def run():
        result = await adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19,
                                                      "enable_zones": True, "configured_zones_only": False}))
        await asyncio.sleep(0.07)
        return result

    result = asyncio.run(run())
    assert result.reason == "manual_hvac_override_detected" and result.rollback_succeeded
    assert hass.states.get("climate.daikin") == FakeState("heat", {"temperature": 19})
    assert hass.states.get("climate.zone").attributes["temperature"] == 25


@pytest.mark.parametrize("phase", ["main_at_final", "main_before_zones", "zone_at_final"])
def test_review_late_target_drift_fails_acquisition_without_reassertion(monkeypatch, phase):
    monkeypatch.setattr(hvac_adapter_module, "_STATE_CONFIRMATION_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(hvac_adapter_module, "_STATE_RECONCILIATION_TIMEOUT_SECONDS", 0)
    hass = FakeHass({"climate.daikin": FakeState("heat", {"temperature": 21 if phase == "zone_at_final" else 20}),
                     "climate.zone": FakeState("heat", {"temperature": 20})})
    adapter = DaikinHVACAdapter(hass, {CONF_DAIKIN_CLIMATE: "climate.daikin", CONF_CLIMATE_ZONES: ["climate.zone"]})
    entity = "climate.zone" if phase == "zone_at_final" else "climate.daikin"
    pending = None
    drifted = False

    async def save(record):
        nonlocal pending, drifted
        if record is not None:
            pending = record["entity_id"]
        elif pending == entity and not drifted:
            # An already running schedule publishes a different target after
            # initial authoritative readback, before the transaction commits.
            drifted = True
            hass.states.values[entity] = FakeState("heat", {"temperature": 20})

    adapter.set_confirmation_persistence_callback(save)
    result = asyncio.run(adapter.async_execute(_action({
        "hvac_mode": "heat", "target_temperature": 21,
        "enable_zones": phase != "main_at_final", "configured_zones_only": True,
    })))
    assert drifted
    assert not result.applied and result.rollback_succeeded
    assert result.reason == "hvac_state_confirmation_failed"
    assert sum(call[2].get("temperature") == 21 for call in hass.services.calls) == 1
    if phase == "main_before_zones":
        assert all(call[2]["entity_id"] != "climate.zone" for call in hass.services.calls)


class ClassifierClock:
    """Controlled HA timer and external classifier trigger/settling behavior.

    The classifier requires BOTH helpers for ambiguous device feedback. User
    contexts take priority; targets trigger after 3 seconds, modes after 5,
    then ambiguous direct changes settle for another 3 seconds. This models
    the expanded automation, not an asserted capture of the rolled-out trace.
    """

    def __init__(self, monkeypatch, hass):
        self.elapsed = 0.0
        self.epoch = datetime(2026, 10, 18, 4, tzinfo=UTC)
        self.hass = hass
        self.events = []
        self.decisions = []
        self.manual = False
        monkeypatch.setattr(hvac_adapter_module.dt_util, "utcnow", self.utcnow)
        monkeypatch.setattr(hvac_adapter_module, "asyncio", SimpleNamespace(
            get_running_loop=lambda: self, sleep=self.sleep,
            create_task=asyncio.create_task, gather=asyncio.gather, timeout=asyncio.timeout,
        ))

    def time(self):
        return self.elapsed

    def utcnow(self):
        return self.epoch + timedelta(seconds=self.elapsed)

    def later(self, when, callback):
        self.events.append((when, callback))

    async def sleep(self, delay):
        self.advance(self.elapsed + delay)
        await asyncio.sleep(0)

    def advance(self, until):
        while self.events and min(item[0] for item in self.events) <= until:
            when, callback = min(self.events, key=lambda item: item[0])
            self.events.remove((when, callback))
            self.elapsed = when
            self.expire_timer()
            callback()
        self.elapsed = until
        self.expire_timer()

    def expire_timer(self):
        state = self.hass.states.get("timer.scheduler_guard")
        if state.state == "active" and self.utcnow() >= datetime.fromisoformat(state.attributes["finishes_at"]):
            self.hass.states.values["timer.scheduler_guard"] = "idle"
            # The classifier's timer-stopped branch clears the scheduler flag.
            self.hass.states.values["input_boolean.scheduler_change"] = "off"

    def feedback(self, entity, state, *, user=False):
        previous = self.hass.states.get(entity)
        self.hass.states.values[entity] = state
        trigger = 5 if previous.state != state.state else 3

        def classify():
            guarded = (self.hass.states.get("timer.scheduler_guard").state == "active"
                       and self.hass.states.get("input_boolean.scheduler_change").state == "on")
            manual = user or not guarded
            self.decisions.append((entity, self.elapsed, manual))
            self.manual |= manual

        self.later(self.elapsed + trigger + (0 if user else 3), classify)


def _classifier_adapter(monkeypatch):
    hass = FakeHass({
        "climate.daikin": FakeState("cool", {"temperature": 24}),
        "climate.zone": FakeState("cool", {"temperature": 24}),
        "switch.zone": "off", "automation.climate": "on",
        "input_boolean.scheduler_change": "off", "timer.scheduler_guard": "idle",
    })
    clock = ClassifierClock(monkeypatch, hass)
    adapter = DaikinHVACAdapter(hass, {
        CONF_DAIKIN_CLIMATE: "climate.daikin",
        CONF_CLIMATE_ZONES: ["climate.zone", "switch.zone"],
        CONF_CLIMATE_CHANGE_FROM_SCHEDULER: "input_boolean.scheduler_change",
        CONF_CLIMATE_SCHEDULER_GUARD_TIMER: "timer.scheduler_guard",
    })
    adapter.set_manual_override_check(lambda: clock.manual)
    return hass, clock, adapter


@pytest.mark.parametrize("delay", [30.341, 179.8])
@pytest.mark.parametrize("service_timeout", [False, True])
def test_external_classifier_delayed_target_and_zone_clamp_stay_guarded(monkeypatch, delay, service_timeout):
    """Exact 24->19 C feedback 30.341 seconds after target issue, or near lease end."""
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call
    refreshes = []
    records = []
    adapter.set_command_callback(records.append)

    async def dispatch(domain, service, data, **kwargs):
        if domain == "climate":
            hass.services.calls.append((domain, service, data))
            clock.later(clock.elapsed + delay, lambda: clock.feedback(
                "climate.daikin", FakeState("cool", {"temperature": 19})))
            clock.later(clock.elapsed + delay + 0.022, lambda: clock.feedback(
                "climate.zone", FakeState("cool", {"temperature": 21})))
            if service_timeout:
                raise TimeoutError
        else:
            await original(domain, service, data, **kwargs)

    async def refresh(_hass, entity):
        refreshes.append((clock.elapsed, entity))

    hass.services.async_call = dispatch
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", refresh)

    async def run():
        result = await adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19}))
        assert result.applied and result.saved_main_state == {}
        assert result.pre_state[CONF_DAIKIN_CLIMATE] == "cool"
        clock.advance(delay + 8)
        assert not clock.manual and len(clock.decisions) == 2
        assert all(not decision[2] for decision in clock.decisions)
        assert len([call for call in hass.services.calls if call[0] == "timer"]) == 1
        assert len([call for call in hass.services.calls if call[0] == "climate"]) == 1
        issued = next(item for item in records if item["stage"] == "issued" and item["domain"] == "climate")
        assert datetime.fromisoformat(issued["deadline"]) == clock.epoch + timedelta(seconds=180)
        clock.advance(192)
        assert hass.states.get("timer.scheduler_guard").state == "idle"
        assert hass.states.get("input_boolean.scheduler_change").state == "off"

    asyncio.run(run())
    assert refreshes


def test_external_classifier_old_guard_reproduces_false_manual_override(monkeypatch):
    """Negative control establishes that the model detects the original fault."""
    hass, clock, _ = _classifier_adapter(monkeypatch)
    hass.states.values["timer.scheduler_guard"] = FakeState("active", {
        "finishes_at": (clock.epoch + timedelta(seconds=30)).isoformat(),
    })
    hass.states.values["input_boolean.scheduler_change"] = "on"
    clock.advance(32.043)
    clock.feedback("climate.daikin", FakeState("cool", {"temperature": 19}))
    clock.advance(38.043)
    assert clock.manual


def test_external_classifier_explicit_user_supersedes_during_guard(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call

    async def dispatch(domain, service, data, **kwargs):
        if domain == "climate":
            hass.services.calls.append((domain, service, data))
            clock.later(10, lambda: clock.feedback("climate.daikin", FakeState("cool", {"temperature": 25}), user=True))
        else:
            await original(domain, service, data, **kwargs)

    hass.services.async_call = dispatch
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", lambda *args: asyncio.sleep(0))
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19})))
    assert result.reason == "manual_hvac_override_detected" and result.rollback_succeeded
    assert clock.elapsed < 14 and clock.manual
    assert hass.states.get("climate.daikin").attributes["temperature"] == 25
    assert len([call for call in hass.services.calls if call[0] == "climate"]) == 1
    clock.advance(192)
    assert hass.states.get("timer.scheduler_guard").state == "idle"


@pytest.mark.parametrize("domain,service,entity", [
    ("climate", "set_temperature", "climate.zone"),
    ("switch", "turn_on", "switch.zone"),
    ("automation", "turn_on", "automation.climate"),
])
def test_guard_renews_only_for_next_write_in_long_transaction(monkeypatch, domain, service, entity):
    hass, clock, adapter = _classifier_adapter(monkeypatch)

    async def run():
        assert await adapter._async_arm_scheduler_guard()
        clock.advance(179)
        data = {"entity_id": entity}
        if domain == "climate":
            data["temperature"] = 19
        await adapter._async_command(hass, domain, service, data)
        end = datetime.fromisoformat(hass.states.get("timer.scheduler_guard").attributes["finishes_at"])
        assert end >= clock.epoch + timedelta(seconds=369)
        assert len([call for call in hass.services.calls if call[0] == "timer"]) == 2
        clock.advance(371)
        assert hass.states.get("timer.scheduler_guard").state == "idle"

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
def test_guard_preserves_longer_shared_timer_even_on_helper_failure(monkeypatch, fail):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    end = clock.epoch + timedelta(minutes=10)
    hass.states.values["timer.scheduler_guard"] = FakeState("active", {"finishes_at": end.isoformat()})
    if fail:
        hass.services.fail_services.add(("input_boolean", "turn_on"))
    assert asyncio.run(adapter._async_arm_scheduler_guard()) is not fail
    assert hass.states.get("timer.scheduler_guard").attributes["finishes_at"] == end.isoformat()
    assert not any(domain == "timer" or service == "turn_off" for domain, service, _ in hass.services.calls)


@pytest.mark.parametrize("finishes", [None, "bad", "2026-10-18T04:10:00"])
def test_guard_unknown_shared_expiry_fails_closed(monkeypatch, finishes):
    hass, _, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["timer.scheduler_guard"] = FakeState("active", {"finishes_at": finishes})
    assert not asyncio.run(adapter._async_arm_scheduler_guard())
    assert hass.services.calls == []


@pytest.mark.parametrize("remaining", [0, 8, 100])
def test_recovery_guard_uses_original_deadline_without_poll_renewal(monkeypatch, remaining):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    issued = clock.epoch - timedelta(seconds=180 - remaining)
    record = {"entity_id": "climate.daikin", "domain": "climate", "service": "set_temperature",
              "requested": {"temperature": 19}, "context_id": "old",
              "issued_at": issued.isoformat(), "deadline": (issued + timedelta(seconds=180)).isoformat()}
    persisted = []

    async def save(value):
        persisted.append(value)

    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", lambda *args: asyncio.sleep(0))
    adapter.set_confirmation_persistence_callback(save, record)
    asyncio.run(adapter._async_reconcile_recovery())
    assert persisted[-1] is None and clock.elapsed <= remaining + 0.01
    timers = [call for call in hass.services.calls if call[0] == "timer"]
    if remaining:
        assert len(timers) == 1 and timers[0][2]["duration"] == remaining + 11
        clock.advance(remaining + 12)
    else:
        assert not timers
    assert hass.states.get("timer.scheduler_guard").state == "idle"
    assert not any(call[0] == "climate" for call in hass.services.calls)


@pytest.mark.parametrize("failure", ["timer", "helper_noop", "cancel", "short_timer", "lost_timer", "expired"])
def test_guard_failure_and_cancellation_never_dispatch_or_claim_restoration(monkeypatch, failure):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call
    saved = []
    events = []

    async def persist(record):
        saved.append(record)

    async def dispatch(domain, service, data, **kwargs):
        if domain == "timer" and failure == "timer":
            raise TimeoutError
        await original(domain, service, data, **kwargs)
        if domain == "input_boolean":
            if failure == "helper_noop":
                hass.states.values[data["entity_id"]] = "off"
            elif failure == "cancel":
                raise asyncio.CancelledError
            elif failure == "short_timer":
                hass.states.values["timer.scheduler_guard"] = FakeState("active", {
                    "finishes_at": (clock.epoch + timedelta(seconds=5)).isoformat(),
                })
            elif failure == "lost_timer":
                hass.states.values.pop("timer.scheduler_guard")
            elif failure == "expired":
                clock.advance(181)

    hass.services.async_call = dispatch
    adapter.set_confirmation_persistence_callback(persist)
    adapter.set_command_callback(events.append)

    async def run():
        if failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await adapter._async_command(hass, "climate", "set_temperature",
                                             {"entity_id": "climate.daikin", "temperature": 19})
            # The climate intent never reached dispatch. Retire it without
            # shortening the finite shared timer or issuing compensation.
            assert saved[-1] is None
        else:
            with pytest.raises(hvac_adapter_module._HVACStateConfirmationError):
                await adapter._async_command(hass, "climate", "set_temperature",
                                             {"entity_id": "climate.daikin", "temperature": 19})
            assert saved[-1] is None
        assert not any(item["domain"] == "climate" for item in events)
        assert not any(domain == "climate" or service in {"cancel", "turn_off"}
                       for domain, service, _ in hass.services.calls)
        if failure != "lost_timer":
            clock.advance(192)
            assert hass.states.get("timer.scheduler_guard").state == "idle"

    asyncio.run(run())


def test_failed_recovery_guard_waits_original_lease_and_retains_baseline(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.services.fail_services.add(("timer", "start"))
    record = {"entity_id": "climate.daikin", "domain": "climate", "service": "set_temperature",
              "requested": {"temperature": 19}, "context_id": "old",
              "issued_at": clock.epoch.isoformat(), "deadline": (clock.epoch + timedelta(seconds=180)).isoformat()}
    baseline = {"hvac_mode": "cool", "target_temperature": 25}

    persisted = []

    async def persist(record):
        assert clock.elapsed >= 180
        persisted.append(record)

    adapter.set_confirmation_persistence_callback(persist, record)
    result = asyncio.run(adapter.async_restore(saved_main_state=baseline))
    assert not result.applied and not result.rollback_succeeded
    assert result.saved_main_state == baseline
    assert adapter._recovery_confirmation is None and persisted
    assert all(value is None for value in persisted)
    assert baseline == {"hvac_mode": "cool", "target_temperature": 25}
    assert not any(domain == "climate" for domain, _, _ in hass.services.calls)


def test_external_classifier_full_incident_sequence_preserves_original_off_baseline(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["climate.daikin"] = FakeState("off", {"temperature": 19})
    hass.states.values["climate.zone"] = FakeState("off", {"temperature": 24})
    original = hass.services.async_call
    baseline_updates = []

    async def persist_main(value):
        baseline_updates.append(dict(value))

    async def dispatch(domain, service, data, **kwargs):
        if domain != "climate":
            await original(domain, service, data, **kwargs)
            return
        hass.services.calls.append((domain, service, data))
        delay, mode, target = {
            "turn_on": (0.978, "heat", 19),
            "set_hvac_mode": (0.669, "cool", 24),
            "set_temperature": (30.341, "cool", 19),
        }[service]
        clock.later(clock.elapsed + delay, lambda: clock.feedback(
            "climate.daikin", FakeState(mode, {"temperature": target})))
        if service == "set_temperature":
            clock.later(clock.elapsed + delay + 0.022, lambda: clock.feedback(
                "climate.zone", FakeState("cool", {"temperature": 21})))

    hass.services.async_call = dispatch
    adapter.set_main_state_persistence_callback(persist_main)
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", lambda *args: asyncio.sleep(0))
    result = asyncio.run(adapter.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19})))
    assert result.applied
    assert [call[1] for call in hass.services.calls if call[0] == "climate"] == [
        "turn_on", "set_hvac_mode", "set_temperature",
    ]
    assert baseline_updates and all(item["hvac_mode"] == "off" and item["target_temperature"] == 19
                                    for item in baseline_updates)
    assert baseline_updates[-1]["rollback_active_hvac_mode"] == "heat"
    clock.advance(clock.elapsed + 9)
    assert len(clock.decisions) == 4 and not clock.manual
    clock.advance(200)
    assert hass.states.get("timer.scheduler_guard").state == "idle"


def test_external_classifier_expiry_does_not_renew_uncertainty_or_confirm_late_feedback(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call
    records = []
    adapter.set_command_callback(records.append)

    async def dispatch(domain, service, data, **kwargs):
        if domain == "climate":
            hass.services.calls.append((domain, service, data))
            clock.later(192, lambda: clock.feedback("climate.daikin", FakeState("cool", {"temperature": 19})))
        else:
            await original(domain, service, data, **kwargs)

    hass.services.async_call = dispatch
    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", lambda *args: asyncio.sleep(0))

    async def run():
        await adapter._async_command(
            hass, "climate", "set_temperature", {"entity_id": "climate.daikin", "temperature": 19},
        )
        assert not await adapter._async_confirm_hvac_state("climate.daikin", {"target_temperature": 19})
        assert clock.elapsed == 180
        assert not any(record["domain"] == "climate" and record["stage"] == "confirmed" for record in records)
        clock.advance(200)
        assert clock.manual and hass.states.get("timer.scheduler_guard").state == "idle"
        assert len([call for call in hass.services.calls if call[0] == "timer"]) == 1
        assert len([call for call in hass.services.calls if call[0] == "climate"]) == 1

    asyncio.run(run())


def test_guard_does_not_replace_paused_shared_timer(monkeypatch):
    hass, _, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["timer.scheduler_guard"] = FakeState("paused", {"remaining": "00:10:00"})
    assert not asyncio.run(adapter._async_arm_scheduler_guard())
    assert not hass.services.calls


@pytest.mark.parametrize("restoring,changed", [(False, "main"), (False, "zone"), (True, "zone"), (True, "main")])
def test_guard_yield_respects_nonclimate_acquisition_and_entity_scoped_restoration(monkeypatch, restoring, changed):
    hass, _, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call
    manual = False
    zones = set()

    async def dispatch(domain, service, data, **kwargs):
        nonlocal manual
        await original(domain, service, data, **kwargs)
        if domain == "input_boolean":
            manual = changed == "main"
            if changed == "zone":
                zones.add("switch.zone")

    hass.services.async_call = dispatch
    adapter.set_manual_override_check(lambda: manual)
    adapter.set_zone_manual_override_check(lambda: zones)

    async def run():
        if restoring and changed == "main":
            await adapter._async_command(hass, "switch", "turn_on", {"entity_id": "switch.zone"},
                                         respect_manual_override=False)
            assert hass.states.get("switch.zone").state == "on"
        else:
            with pytest.raises(hvac_adapter_module._HVACManualOverrideError):
                await adapter._async_command(hass, "switch", "turn_on", {"entity_id": "switch.zone"},
                                             respect_manual_override=not restoring)
            assert hass.states.get("switch.zone").state == "off"

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["acquisition", "zone_acquisition", "restoration"])
def test_noop_refreshes_do_not_extend_or_rearm_shared_guard(monkeypatch, phase):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["climate.daikin"] = FakeState("cool", {"temperature": 19})
    hass.states.values["climate.zone"] = FakeState("cool", {"temperature": 19})
    adapter.entry_data[CONF_CLIMATE_ZONES] = ["climate.zone"]
    original = dict(adapter.entry_data)

    async def run():
        # Existing finite coverage could be our previous write or a companion
        # automation. A fresh adapter on every refresh must not renew either.
        assert await adapter._async_arm_scheduler_guard()
        expiry = hass.states.get("timer.scheduler_guard").attributes["finishes_at"]
        hass.services.calls.clear()
        for when in (40, 120, 179, 195, 240):
            clock.advance(when)
            fresh = DaikinHVACAdapter(hass, original)
            if phase == "restoration":
                result = await fresh.async_restore(
                    {"automation.climate": "on"}, {}, {"hvac_mode": "cool", "target_temperature": 19},
                )
            else:
                result = await fresh.async_execute(_action({
                    "hvac_mode": "cool", "target_temperature": 19,
                    "enable_zones": phase == "zone_acquisition", "configured_zones_only": phase == "zone_acquisition",
                }))
            assert result.applied
            assert not hass.services.calls
        assert datetime.fromisoformat(expiry) == clock.epoch + timedelta(seconds=191)
        assert hass.states.get("timer.scheduler_guard").state == "idle"
        assert hass.states.get("input_boolean.scheduler_change").state == "off"

    asyncio.run(run())


@pytest.mark.parametrize("domain,service,entity", [
    ("switch", "turn_on", "switch.zone"), ("automation", "turn_off", "automation.climate"),
])
def test_nonclimate_guard_failure_blocks_actuators(monkeypatch, domain, service, entity):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.services.fail_services.add(("timer", "start"))
    with pytest.raises(hvac_adapter_module._HVACStateConfirmationError):
        asyncio.run(adapter._async_command(hass, domain, service, {"entity_id": entity}))
    assert not any(call[0] == domain for call in hass.services.calls)
    assert clock.elapsed == 0


def test_review_recovery_guard_failure_does_not_race_an_accepted_mode(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["climate.daikin"] = FakeState("heat", {"temperature": 19})
    hass.services.fail_services.add(("timer", "start"))
    record = {"entity_id": "climate.daikin", "domain": "climate", "service": "set_hvac_mode",
              "requested": {"hvac_mode": "cool"}, "context_id": "accepted",
              "issued_at": clock.epoch.isoformat(), "deadline": (clock.epoch + timedelta(seconds=180)).isoformat()}
    persisted = []
    clock.later(12, lambda: hass.states.values.__setitem__("climate.daikin", FakeState("cool", {"temperature": 24})))

    async def persist(value):
        persisted.append(value)

    monkeypatch.setattr(hvac_adapter_module, "async_update_entity", lambda *args: asyncio.sleep(0))
    adapter.set_confirmation_persistence_callback(persist, record)
    baseline = {"hvac_mode": "off", "target_temperature": 19}
    result = asyncio.run(adapter.async_restore(saved_main_state=baseline))
    assert clock.elapsed >= 12
    assert not result.applied and not result.rollback_succeeded
    assert result.saved_main_state == baseline
    assert not any(domain == "climate" for domain, _, _ in hass.services.calls)
    assert persisted[-1] is None
    assert hass.states.get("climate.daikin").state == "cool"


def test_review_cancel_during_guard_retires_unsent_climate_intent_before_reload(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    original = hass.services.async_call
    persisted, audit = [], []

    async def save(record):
        persisted.append(record)

    async def dispatch(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "input_boolean":
            raise asyncio.CancelledError

    hass.services.async_call = dispatch
    adapter.set_confirmation_persistence_callback(save)
    adapter.set_command_callback(audit.append)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter._async_command(hass, "climate", "set_temperature",
                                          {"entity_id": "climate.daikin", "temperature": 19}))
    assert persisted[-1] is None
    assert adapter._recovery_confirmation is None
    assert not any(record["domain"] == "climate" for record in audit)
    assert not any(domain == "climate" for domain, _, _ in hass.services.calls)
    clock.advance(200)
    assert hass.states.get("timer.scheduler_guard").state == "idle"
    reloaded = DaikinHVACAdapter(hass, adapter.entry_data)
    reloaded.set_confirmation_persistence_callback(save, persisted[-1])
    reloaded.set_command_callback(audit.append)
    result = asyncio.run(reloaded.async_restore(saved_main_state={"hvac_mode": "cool", "target_temperature": 24}))
    assert result.applied and clock.elapsed == 200
    assert not any(record["domain"] == "climate" for record in audit)
    assert not any(domain == "climate" for domain, _, _ in hass.services.calls)


def test_review_idle_automation_noop_refreshes_do_not_keep_guard_active(monkeypatch):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["climate.daikin"] = FakeState("cool", {"temperature": 19})
    hass.states.values["automation.climate"] = FakeState("off", {"current": 0})
    adapter.entry_data[CONF_CLIMATE_AUTOMATIONS] = ["automation.climate"]

    async def run():
        assert await adapter._async_arm_scheduler_guard()
        hass.services.calls.clear()
        for when in (60, 120, 180, 240):
            clock.advance(when)
            fresh = DaikinHVACAdapter(hass, adapter.entry_data)
            result = await fresh.async_execute(_action({"hvac_mode": "cool", "target_temperature": 19}))
            assert result.applied and not result.command_sent
            assert not hass.services.calls
        assert hass.states.get("timer.scheduler_guard").state == "idle"
        assert hass.states.get("input_boolean.scheduler_change").state == "off"
        clock.feedback("climate.daikin", FakeState("cool", {"temperature": 25}))
        clock.advance(246)
        assert clock.manual

    asyncio.run(run())


@pytest.mark.parametrize("service,requested,initial", [
    ("set_hvac_mode", {"hvac_mode": "cool"}, "heat"), ("turn_on", {}, "off"),
])
@pytest.mark.parametrize("remaining,guard_delay,feedback_at,confirmed,queued_delay", [
    (8, 7, 6, True, 0), (8, 8, 8, False, 0), (8, 12, 10, False, 0), (0, 0, 0, False, 0),
    (8, 7, 8.5, False, 2),
])
def test_review_recovery_guard_setup_cannot_confirm_past_original_deadline(
    monkeypatch, service, requested, initial, remaining, guard_delay, feedback_at, confirmed, queued_delay,
):
    hass, clock, adapter = _classifier_adapter(monkeypatch)
    hass.states.values["climate.daikin"] = FakeState(initial, {"temperature": 19})
    original = hass.services.async_call
    audit, persisted = [], []
    issued = clock.epoch - timedelta(seconds=180 - remaining)
    record = {"entity_id": "climate.daikin", "domain": "climate", "service": service,
              "requested": requested, "context_id": "original",
              "issued_at": issued.isoformat(), "deadline": (issued + timedelta(seconds=180)).isoformat()}
    clock.later(feedback_at, lambda: hass.states.values.__setitem__(
        "climate.daikin", FakeState("cool", {"temperature": 24})))

    async def dispatch(domain, service, data, **kwargs):
        await original(domain, service, data, **kwargs)
        if domain == "input_boolean":
            # A helper can complete while device feedback arrives. Its wait
            # must consume the saved lease, not grant authority after expiry.
            clock.advance(guard_delay)

    async def save(value):
        persisted.append(value)

    original_wait = adapter._async_wait_for_climate

    async def queued_wait(entity, matches):
        # Model queued state processing between the post-guard check and the
        # first readback poll, including device feedback after lease expiry.
        clock.advance(clock.elapsed + queued_delay)
        return await original_wait(entity, matches)

    monkeypatch.setattr(adapter, "_async_wait_for_climate", queued_wait)
    hass.services.async_call = dispatch
    adapter.set_command_callback(audit.append)
    adapter.set_confirmation_persistence_callback(save, record)
    asyncio.run(adapter._async_reconcile_recovery())
    command_audit = [item for item in audit if item.get("context_id") == "original"]
    assert any(item["stage"] == "confirmed" for item in command_audit) is confirmed
    assert any(item["stage"] == "readback_failed" for item in command_audit) is not confirmed
    assert persisted[-1] is None and adapter._recovery_confirmation is None
    assert record["deadline"] == (clock.epoch + timedelta(seconds=remaining)).isoformat()
    assert not any(domain == "climate" for domain, _, _ in hass.services.calls)
    clock.advance(25)
    assert hass.states.get("timer.scheduler_guard").state == "idle"
