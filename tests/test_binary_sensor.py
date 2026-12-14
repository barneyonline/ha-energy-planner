"""Tests for binary sensor state semantics."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.ha_energy_planner import binary_sensor as binary_sensor_module
from custom_components.ha_energy_planner.binary_sensor import (
    BINARY_SENSORS,
    PlannerBinarySensor,
    _current_plan_block_reason,
)
from custom_components.ha_energy_planner.entity import RECORDER_STATE_ATTRIBUTES_TARGET_BYTES
from custom_components.ha_energy_planner.models import InputHealth
from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint


class _AvailableStates:
    def __init__(self, entry_data: dict[str, object]) -> None:
        self._entity_ids = {
            item.strip() for value in entry_data.values() for item in str(value or "").split(",") if "." in item
        }

    def get(self, entity_id: str) -> object | None:
        if entity_id not in self._entity_ids:
            return None
        attributes = {"temperature": 21.0} if entity_id.startswith("climate.") else {}
        return SimpleNamespace(state="on", attributes=attributes)


class _AvailableServices:
    @staticmethod
    def has_service(domain: str, service: str) -> bool:
        return bool(domain and service)


def _armed_runtime(
    entry_data: dict[str, object],
    *,
    health: object = InputHealth.HEALTHY,
    status: str = "current",
    confidence: float = 1.0,
) -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "entry": SimpleNamespace(data=entry_data),
        "hass": SimpleNamespace(
            states=_AvailableStates(entry_data),
            services=_AvailableServices(),
        ),
        "data": SimpleNamespace(
            health=health,
            status=status,
            confidence=confidence,
            confidence_breakdown={
                "tariff": confidence,
                "solar": confidence,
                "load": confidence,
                "climate": confidence,
                "ev": confidence,
                "enphase": confidence,
            },
            created_at=now,
            interval_minutes=5,
            horizon_hours=24,
            estimated_cost_horizon_hours=24,
            input_issues=[],
        ),
        "last_refresh_metadata": {"succeeded": True, "completed_at": now},
    }


def test_binary_sensor_setup_and_entity_state(monkeypatch: object) -> None:
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry-1"),
        data=SimpleNamespace(health=InputHealth.HEALTHY),
        store=SimpleNamespace(data={"ownership": {}, "production": {"armed": False}}),
        entry_data={},
        options={},
        dry_run=True,
        active_control=False,
        hass=SimpleNamespace(
            states=_AvailableStates({}),
            services=_AvailableServices(),
        ),
    )
    entry = SimpleNamespace(entry_id="entry-1", runtime_data=coordinator)
    added: list[object] = []

    asyncio.run(binary_sensor_module.async_setup_entry(SimpleNamespace(), entry, added.extend))
    entity = PlannerBinarySensor(coordinator, BINARY_SENSORS[0])

    assert len(added) == len(BINARY_SENSORS)
    assert entity.is_on is False
    assert entity.extra_state_attributes["mode"] == "review"


def test_armed_state_write_shares_fresh_readiness_with_attributes(
    status_hass, monkeypatch, attach_status_entity,
) -> None:
    async def run() -> None:
        async with status_hass() as hass:
            reads = []

            def armed_attrs(_coordinator):
                armed = len(reads) % 2 == 0
                reads.append(armed)
                return {"armed": armed}

            monkeypatch.setattr(binary_sensor_module, "_armed_attrs", armed_attrs)
            coordinator = SimpleNamespace(
                entry=SimpleNamespace(entry_id="entry-1"), last_update_success=True,
                store=SimpleNamespace(data={}),
            )

            def make_entity(description):
                entity = PlannerBinarySensor(coordinator, replace(description, translation_key=None))
                return attach_status_entity(hass, entity, "binary_sensor")

            entity = make_entity(BINARY_SENSORS[0])
            for expected in (True, False):
                entity.async_write_ha_state()
                state = hass.states.get(entity.entity_id)
                assert state is not None
                assert state.state == ("on" if expected else "off")
                assert state.attributes["armed"] is expected
            climate = make_entity(BINARY_SENSORS[1])
            climate.async_write_ha_state()
            assert hass.states.get(climate.entity_id).state == "off"
            assert reads == [True, False]
            assert entity.is_on is True
            assert entity.extra_state_attributes["armed"] is False

    asyncio.run(run())


def test_binary_sensor_attributes_use_shared_recorder_budget() -> None:
    coordinator = SimpleNamespace(entry=SimpleNamespace(entry_id="entry-1"))
    description = replace(
        BINARY_SENSORS[0],
        attrs_fn=lambda coordinator: {"evidence": ["⚡" * 10_000] * 20},
    )

    attrs = PlannerBinarySensor(coordinator, description).extra_state_attributes
    encoded_size = len(json.dumps(attrs, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    assert encoded_size <= RECORDER_STATE_ATTRIBUTES_TARGET_BYTES
    assert attrs["attributes_truncated"] is True


def test_armed_sensor_exposes_active_gate_and_pause_reason() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    options = {"ev_control_enabled": True, "planner_enabled": True}
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                },
                "control_pause": {"active": True, "reason": "maintenance"},
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        **_armed_runtime(entry_data),
    )
    description = BINARY_SENSORS[0]

    assert description.value_fn(coordinator) is False
    attrs = description.attrs_fn(coordinator)
    assert attrs["automatic_control"] is False
    assert attrs["arming_requested"] is True
    assert attrs["reason"] == "planner_paused"
    assert attrs["required_control_areas"] == ["ev"]


def test_armed_sensor_keeps_unpaused_control_area_active() -> None:
    entry_data = {
        "ev_charger_entity": "switch.ev",
        "daikin_climate_entity": "climate.daikin",
    }
    options = {
        "ev_control_enabled": True,
        "climate_control_enabled": True,
        "planner_enabled": True,
    }
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                },
                "control_pause": {"active": True, "assets": ["ev"]},
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **_armed_runtime(entry_data),
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is True
    assert attrs["automatic_control"] is True
    assert attrs["reason"] == "armed"
    assert attrs["available_control_areas"] == ["hvac"]
    assert attrs["paused_control_areas"] == ["ev"]

    coordinator.active_control = False
    blocked_attrs = BINARY_SENSORS[0].attrs_fn(coordinator)
    assert blocked_attrs["armed"] is False
    assert blocked_attrs["reason"] == "active_control_not_ready"


def test_armed_sensor_rejects_unsafe_current_plan() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    options = {"ev_control_enabled": True, "planner_enabled": True}
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                }
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **_armed_runtime(entry_data, health=InputHealth.UNSAFE, status="unsafe", confidence=0.0),
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is False
    assert attrs["arming_requested"] is True
    assert attrs["automatic_control"] is False
    assert attrs["current_plan_safe"] is False
    assert attrs["reason"] == "input_health_unsafe"


def test_armed_sensor_rejects_stale_or_failed_refresh_evidence() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    options = {"ev_control_enabled": True, "planner_enabled": True}
    runtime = _armed_runtime(entry_data)
    runtime["data"].created_at -= timedelta(hours=1)
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                }
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **runtime,
    )

    stale = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert stale["armed"] is False
    assert stale["reason"] == "current_plan_stale"

    coordinator.data.created_at = coordinator.last_refresh_metadata["completed_at"]
    coordinator.last_refresh_metadata["succeeded"] = False
    failed = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert failed["armed"] is False
    assert failed["reason"] == "current_plan_refresh_unconfirmed"


def test_armed_sensor_does_not_treat_an_unavailable_area_as_unpaused_authority() -> None:
    entry_data = {
        "ev_charger_entity": "switch.ev",
        "daikin_climate_entity": "climate.daikin",
    }
    options = {
        "ev_control_enabled": True,
        "climate_control_enabled": True,
        "planner_enabled": True,
    }
    runtime = _armed_runtime(entry_data)
    runtime["hass"].states._entity_ids.remove("climate.daikin")
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                },
                "control_pause": {"active": True, "assets": ["ev"]},
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **runtime,
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is False
    assert attrs["ready_control_areas"] == ["ev"]
    assert attrs["blocked_control_areas"] == ["hvac"]
    assert attrs["available_control_areas"] == []
    assert attrs["paused_control_areas"] == ["ev"]

    coordinator.hass.states._entity_ids.remove("switch.ev")
    coordinator.store.data["control_pause"] = {}
    no_ready_area = BINARY_SENSORS[0].attrs_fn(coordinator)
    assert no_ready_area["armed"] is False
    assert no_ready_area["reason"] == "no_ready_control_area"


def test_armed_sensor_ignores_unrelated_optional_entity_availability() -> None:
    entry_data = {
        "ev_charger_entity": "switch.ev",
        "carbon_intensity_forecast_entity": "sensor.carbon",
    }
    options = {"ev_control_enabled": True, "planner_enabled": True}
    runtime = _armed_runtime(entry_data, health=InputHealth.DEGRADED, confidence=0.65)
    runtime["hass"].states._entity_ids.remove("sensor.carbon")
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                }
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **runtime,
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is True
    assert attrs["ready_control_areas"] == ["ev"]
    assert attrs["blocked_control_areas"] == []
    assert attrs["available_control_areas"] == ["ev"]


def test_armed_sensor_applies_keep_on_persistent_control_capability() -> None:
    entry_data = {
        "ev_charger_entity": "button.ev_start",
    }
    options = {
        "ev_control_enabled": True,
        "ev_keep_charger_on": True,
        "planner_enabled": True,
    }
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                }
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **_armed_runtime(entry_data),
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is False
    assert attrs["ready_control_areas"] == []
    assert attrs["blocked_control_areas"] == ["ev"]
    assert attrs["reason"] == "no_ready_control_area"


def test_armed_sensor_requires_confidence_eligible_available_area() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    options = {"ev_control_enabled": True, "planner_enabled": True}
    runtime = _armed_runtime(entry_data, health=InputHealth.DEGRADED, confidence=0.4)
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": production_evidence_fingerprint(
                        entry_data,
                        options,
                    ),
                }
            }
        ),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **runtime,
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["armed"] is False
    assert attrs["arming_requested"] is True
    assert attrs["current_plan_safe"] is False
    assert attrs["confidence_eligible_control_areas"] == []
    assert attrs["reason"] == "no_confidence_eligible_control_area"


@pytest.mark.parametrize(
    ("plan", "reason"),
    [
        (None, "current_plan_unavailable"),
        (SimpleNamespace(health="mystery"), "input_health_unsafe"),
        (
            SimpleNamespace(health=InputHealth.HEALTHY, status="unsafe"),
            "current_plan_not_current",
        ),
        (
            SimpleNamespace(
                health=InputHealth.HEALTHY,
                status="current",
                confidence=0.0,
            ),
            "current_plan_confidence_zero",
        ),
        (
            SimpleNamespace(
                health=InputHealth.DEGRADED,
                status="current",
                confidence=0.65,
            ),
            None,
        ),
    ],
)
def test_current_plan_block_reason_is_stable(plan: object | None, reason: str | None) -> None:
    assert _current_plan_block_reason(plan) == reason


def test_current_plan_block_reason_rejects_stale_or_unconfirmed_refresh() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    runtime = _armed_runtime(entry_data)
    plan = runtime["data"]
    refresh = runtime["last_refresh_metadata"]
    now = plan.created_at

    assert (
        _current_plan_block_reason(
            plan,
            now=now,
            last_refresh_metadata=refresh,
        )
        is None
    )

    plan.created_at = now - timedelta(hours=1)
    assert (
        _current_plan_block_reason(
            plan,
            now=now,
            last_refresh_metadata=refresh,
        )
        == "current_plan_stale"
    )

    plan.created_at = now
    refresh["succeeded"] = False
    assert (
        _current_plan_block_reason(
            plan,
            now=now,
            last_refresh_metadata=refresh,
        )
        == "current_plan_refresh_unconfirmed"
    )

    refresh["succeeded"] = True
    plan.estimated_cost_horizon_hours = 1.0
    assert (
        _current_plan_block_reason(
            plan,
            now=now,
            last_refresh_metadata=refresh,
        )
        == "current_plan_coverage_inadequate"
    )


def test_armed_sensor_exposes_startup_auto_recovery_progress() -> None:
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": False,
                    "startup_auto_recovery": {
                        "status": "waiting",
                        "successful_runs": 1,
                        "required_runs": 3,
                        "started_at": "2026-08-15T12:00:00+00:00",
                        "last_reason": "configured_entities_unavailable",
                    },
                }
            }
        ),
        entry_data={"ev_charger_entity": "switch.ev"},
        options={"ev_control_enabled": True},
        dry_run=False,
        active_control=False,
        automatic_control_requested=True,
        **_armed_runtime({"ev_charger_entity": "switch.ev"}),
    )

    attrs = BINARY_SENSORS[0].attrs_fn(coordinator)

    assert attrs["startup_auto_recovery_status"] == "waiting"
    assert attrs["automatic_control"] is False
    assert attrs["automatic_control_requested"] is True
    assert attrs["startup_auto_recovery_successful_runs"] == 1
    assert attrs["startup_auto_recovery_grace_started_at"] == "2026-08-15T12:00:00+00:00"
    assert attrs["startup_auto_recovery_last_reason"] == "configured_entities_unavailable"


def test_armed_sensor_explains_disarmed_and_armed_active_states() -> None:
    entry_data = {"ev_charger_entity": "switch.ev"}
    options = {"ev_control_enabled": True, "planner_enabled": True}
    coordinator = SimpleNamespace(
        store=SimpleNamespace(data={"production": {"armed": False}}),
        entry_data=entry_data,
        options=options,
        dry_run=False,
        active_control=False,
        **_armed_runtime(entry_data),
    )
    description = BINARY_SENSORS[0]

    assert description.attrs_fn(coordinator)["reason"] == "safety_gate_not_armed"
    coordinator.store.data["production"] = {
        "armed": True,
        "dry_run_ready_cycles": 3,
        "dry_run_evidence_fingerprint": production_evidence_fingerprint(
            entry_data,
            options,
        ),
    }
    coordinator.active_control = True
    assert description.attrs_fn(coordinator)["reason"] == "armed"

    coordinator.store.data["production"]["dry_run_ready_cycles"] = 0
    incomplete = description.attrs_fn(coordinator)
    assert incomplete["armed"] is False
    assert incomplete["reason"] == "production_dry_run_evidence_incomplete"


def test_armed_sensor_fails_closed_when_reviewed_evidence_is_stale() -> None:
    coordinator = SimpleNamespace(
        store=SimpleNamespace(
            data={
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "dry_run_evidence_fingerprint": "stale-contract",
                }
            }
        ),
        entry_data={"ev_charger_entity": "switch.ev"},
        options={"ev_control_enabled": True, "planner_enabled": True},
        dry_run=False,
        active_control=True,
        automatic_control_requested=True,
        **_armed_runtime({"ev_charger_entity": "switch.ev"}),
    )
    description = BINARY_SENSORS[0]

    assert description.value_fn(coordinator) is False
    attrs = description.attrs_fn(coordinator)
    assert attrs["armed"] is False
    assert attrs["arming_requested"] is True
    assert attrs["automatic_control"] is False
    assert attrs["mode"] == "review"
    assert attrs["reason"] == "production_evidence_contract_changed"


@pytest.mark.parametrize("key", ["mode", "recovery", "armed", "climate_control_active", "current_state"])
def test_control_status_reports_only_meaningful_changes(status_hass, key, attach_status_entity):
    from custom_components.ha_energy_planner.sensor import SENSORS, PlannerSensor

    async def run():
        async with status_hass() as hass:
            coordinator = SimpleNamespace(entry=SimpleNamespace(entry_id="entry-1"), last_update_success=True)
            binary = key in {"armed", "climate_control_active"}
            domain = "binary_sensor" if binary else "sensor"
            descriptions = BINARY_SENSORS if binary else SENSORS
            description = next(item for item in descriptions if item.key == key)
            attrs = {"armed": True, "reason": "ready"}
            attrs["summary"] = "active" if key == "recovery" else "unrelated"
            value = "active"
            entity_type = PlannerBinarySensor if binary else (description.sensor_type or PlannerSensor)
            entity = entity_type(coordinator, replace(
                description, translation_key=None, attrs_fn=lambda _: attrs,
                value_fn=lambda _: attrs["armed"] if binary else value,
            ))
            attach_status_entity(hass, entity, domain)

            def report():
                entity._handle_coordinator_update()
                return hass.states.get(entity.entity_id)

            entity.async_write_ha_state()
            first = hass.states.get(entity.entity_id)
            assert first.state == ("on" if binary else "active")
            reported = first.last_reported
            assert report().last_reported == reported
            attrs["reason"] = "waiting"
            assert report().attributes["reason"] == "waiting"
            attrs["armed"] = False
            value = "recovery"
            attrs["summary"] = value
            assert report().state == ("off" if binary else "recovery")
            coordinator.last_update_success = False
            unavailable = report()
            assert unavailable.state == "unavailable"
            reported = unavailable.last_reported
            assert report().last_reported == reported
            coordinator.last_update_success = True
            assert report().state == ("off" if binary else "recovery")

    asyncio.run(run())


def test_status_keeps_nested_publication_and_retries_failed_write(status_hass, attach_status_entity, monkeypatch):
    from custom_components.ha_energy_planner.entity import EnergyPlannerEntity
    from custom_components.ha_energy_planner.sensor import SENSORS, PlannerSensor

    async def run():
        async with status_hass() as hass:
            coordinator = SimpleNamespace(entry=SimpleNamespace(entry_id="entry-1"), last_update_success=True)
            description = next(item for item in SENSORS if item.key == "mode")
            value = "active"
            entity = PlannerSensor(coordinator, replace(
                description, translation_key=None, attrs_fn=lambda _: {}, value_fn=lambda _: value,
            ))
            attach_status_entity(hass, entity, "sensor")
            publish = EnergyPlannerEntity._async_write_ha_state
            writes = []

            def write(instance):
                nonlocal value
                writes.append(value)
                if len(writes) == 3:
                    raise RuntimeError("publication failed")
                publish(instance)
                if len(writes) == 1:
                    value = "recovery"
                    instance._handle_coordinator_update()

            monkeypatch.setattr(EnergyPlannerEntity, "_async_write_ha_state", write)
            entity._handle_coordinator_update()
            assert hass.states.get(entity.entity_id).state == "recovery"
            value = "active"
            with pytest.raises(RuntimeError, match="publication failed"):
                entity._handle_coordinator_update()
            entity._handle_coordinator_update()
            assert hass.states.get(entity.entity_id).state == "active"
            assert writes == ["active", "recovery", "active", "active"]

    asyncio.run(run())


def test_switch_and_vehicle_selector_report_control_changes(status_hass, attach_status_entity):
    from custom_components.ha_energy_planner.select import VehicleSelect
    from custom_components.ha_energy_planner.switch import SWITCHES, PlannerSwitch
    from custom_components.ha_energy_planner.vehicles import AUTO, VEHICLES

    async def run():
        async with status_hass() as hass:
            profiles = [{"id": "a", "name": "A"}]
            coordinator = SimpleNamespace(
                entry=SimpleNamespace(entry_id="entry", data={VEHICLES: profiles}), last_update_success=True,
                active_control=False, vehicle_session=SimpleNamespace(
                    selection=AUTO, profile=None, allowed=False, reason="unknown",
                ),
            )
            description = next(item for item in SWITCHES if item.active_control)
            switch = PlannerSwitch(coordinator, replace(description, translation_key=None))
            selector = VehicleSelect(coordinator, "ev_vehicle")
            selector._attr_translation_key = None
            attach_status_entity(hass, switch, "switch")
            attach_status_entity(hass, selector, "select", "ev_vehicle")
            for entity in (switch, selector):
                entity.async_write_ha_state()
                reported = hass.states.get(entity.entity_id).last_reported
                entity._handle_coordinator_update()
                assert hass.states.get(entity.entity_id).last_reported == reported
            coordinator.active_control = True
            switch._handle_coordinator_update()
            assert hass.states.get(switch.entity_id).state == "on"
            profiles.append({"id": "b", "name": "B"})
            selector._handle_coordinator_update()
            assert "B" in hass.states.get(selector.entity_id).attributes["options"]

    asyncio.run(run())
