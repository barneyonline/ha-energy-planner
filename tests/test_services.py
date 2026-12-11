"""Tests for integration-level service handlers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.ha_energy_planner import async_setup
from custom_components.ha_energy_planner.const import (
    ATTR_ASSET,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DURATION_MINUTES,
    ATTR_READY_BY,
    ATTR_REASON,
    CONF_BYPASS_SAFETY_GATES,
    CONF_EV_CHARGING,
    CONF_EV_KEEP_CHARGER_ON,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
    CONF_HOUSEHOLD_LOAD,
    CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES,
    DOMAIN,
    SERVICE_ARM_PRODUCTION_CONTROL,
    SERVICE_DISARM_PRODUCTION_CONTROL,
    SERVICE_EXPORT_SUPPORT_BUNDLE,
    SERVICE_PAUSE_CONTROL,
    SERVICE_REPLAN,
    SERVICE_RESTORE_SAFE_STATE,
    SERVICE_RESUME_CONTROL,
    SERVICE_RUN_PREFLIGHT,
    SERVICE_SET_EV_READY_BY,
    SERVICE_SET_MANUAL_HVAC_OVERRIDE,
)
from custom_components.ha_energy_planner.coordinator import EnergyPlannerCoordinator
from custom_components.ha_energy_planner.models import EnergyPlan, InputHealth, OutcomeResult, PlannerMode
from custom_components.ha_energy_planner.preflight import build_preflight_report, production_evidence_fingerprint


@dataclass(slots=True)
class FakeCall:
    """Minimal Home Assistant service call."""

    data: dict[str, Any]


class FakeServices:
    """Capture registered service handlers."""

    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], Any] = {}
        self.schemas: dict[tuple[str, str], Any] = {}
        self.available: set[tuple[str, str]] = {
            ("haeo", "optimize"),
            ("select", "select_option"),
            ("fake_ai", "advice"),
        }

    def async_register(self, domain: str, service: str, handler: Any, **kwargs: Any) -> None:
        self.handlers[(domain, service)] = handler
        self.schemas[(domain, service)] = kwargs.get("schema")
        self.available.add((domain, service))

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.available


@dataclass(slots=True)
class FakeState:
    """Minimal Home Assistant state."""

    state: str = "on"
    attributes: dict[str, Any] | None = None


class FakeStates:
    """Minimal state registry."""

    def __init__(self) -> None:
        self.values = {
            "sensor.import_price": "0.25",
            "sensor.export_price": "0.08",
            "sensor.pv_forecast": "2.5",
            "sensor.baseline_load": "1.2",
            "sensor.battery_soc": "55",
            "select.enphase_profile": "AI Optimisation",
            "climate.daikin": "heat",
            "input_number.climate_low": "18",
            "input_number.climate_high": "24",
            "person.home": "home",
            "input_boolean.ev_start": "off",
            "input_boolean.ev_stop": "on",
            "sensor.ev_soc": "60",
            "binary_sensor.ev_charging": "off",
            "sensor.ev_target": "80",
        }

    def get(self, entity_id: str) -> FakeState | None:
        value = self.values.get(entity_id)
        if value is None:
            return None
        attributes = {"temperature": 21.0} if entity_id.startswith("climate.") else None
        if entity_id == "select.enphase_profile":
            attributes = {"options": ["AI Optimisation", "Self-Consumption", "Full Backup"]}
        return FakeState(value, attributes)


class FakeConfigEntries:
    """Return fake config entries."""

    def __init__(self, coordinator: EnergyPlannerCoordinator) -> None:
        self.coordinator = coordinator

    def async_entries(self, domain: str) -> list[Any]:
        return [type("Entry", (), {"entry_id": "entry-1", "runtime_data": self.coordinator})()]


class FakeHass:
    """Minimal Home Assistant object."""

    def __init__(self, coordinator: EnergyPlannerCoordinator) -> None:
        self.config_entries = FakeConfigEntries(coordinator)
        self.services = FakeServices()
        self.states = FakeStates()
        self.config = type("Config", (), {"components": {"recorder"}})()
        self.data: dict[str, Any] = {}
        self.created_tasks: list[Any] = []

    def async_create_task(self, coro: Any) -> None:
        self.created_tasks.append(coro)


def test_non_response_services_await_coordinator_work() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    calls = [
        (SERVICE_REPLAN, {}),
        (SERVICE_RESTORE_SAFE_STATE, {ATTR_REASON: "test_restore"}),
        (SERVICE_SET_EV_READY_BY, {ATTR_READY_BY: "08:30"}),
        (
            SERVICE_SET_MANUAL_HVAC_OVERRIDE,
            {ATTR_DURATION_MINUTES: 15, ATTR_REASON: "test_override"},
        ),
        (SERVICE_ARM_PRODUCTION_CONTROL, {ATTR_REASON: "test_arm"}),
        (SERVICE_DISARM_PRODUCTION_CONTROL, {ATTR_REASON: "test_disarm"}),
        (SERVICE_PAUSE_CONTROL, {ATTR_DURATION_MINUTES: 60, ATTR_REASON: "test_pause", ATTR_ASSET: "ev"}),
        (SERVICE_RESUME_CONTROL, {ATTR_REASON: "test_resume"}),
    ]
    for service, data in calls:
        handler = hass.services.handlers[(DOMAIN, service)]
        asyncio.run(handler(FakeCall(data)))

    assert coordinator.awaited == [
        ("replan", None),
        ("restore", "test_restore"),
        ("ready_by", "08:30"),
        ("manual_override", (15, "test_override")),
        ("arm", "test_arm"),
        ("disarm", "test_disarm"),
        ("pause", (60, "test_pause", "ev")),
        ("resume", "test_resume"),
    ]
    assert hass.created_tasks == []


def test_manual_hvac_override_service_reports_release_failure() -> None:
    coordinator = _coordinator()

    async def failed_override(duration: int, reason: str) -> object:
        coordinator.awaited.append(("manual_override", (duration, reason)))
        return SimpleNamespace(result=OutcomeResult.FAILED, reason="hvac_release_failed")

    coordinator.async_set_manual_hvac_override = failed_override
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(
            hass.services.handlers[(DOMAIN, SERVICE_SET_MANUAL_HVAC_OVERRIDE)](
                FakeCall({ATTR_DURATION_MINUTES: 15, ATTR_REASON: "test_override"})
            )
        )

    assert error.value.translation_key == "restore_safe_state_failed"
    assert coordinator.awaited == [("manual_override", (15, "test_override"))]


def test_set_ev_ready_by_schema_validates_and_normalizes_time() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    schema = hass.services.schemas[(DOMAIN, SERVICE_SET_EV_READY_BY)]

    assert schema({ATTR_READY_BY: "8:05:00"}) == {ATTR_READY_BY: "08:05"}


def test_set_ev_ready_by_schema_rejects_invalid_time() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    schema = hass.services.schemas[(DOMAIN, SERVICE_SET_EV_READY_BY)]

    try:
        schema({ATTR_READY_BY: "24:90"})
    except Exception as err:  # noqa: BLE001 - assert schema rejects invalid service data.
        assert "ready_by must be a valid local time" in str(err)
    else:
        raise AssertionError("Invalid ready_by time was accepted")


def test_reason_code_schemas_accept_compact_codes() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    restore_schema = hass.services.schemas[(DOMAIN, SERVICE_RESTORE_SAFE_STATE)]
    manual_schema = hass.services.schemas[(DOMAIN, SERVICE_SET_MANUAL_HVAC_OVERRIDE)]

    assert restore_schema({ATTR_REASON: " user.restore-1 "}) == {ATTR_REASON: "user.restore-1"}
    assert manual_schema({ATTR_DURATION_MINUTES: "15", ATTR_REASON: "manual:test_1"}) == {
        ATTR_DURATION_MINUTES: 15,
        ATTR_REASON: "manual:test_1",
    }


def test_reason_code_schemas_reject_free_form_sensitive_text() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    restore_schema = hass.services.schemas[(DOMAIN, SERVICE_RESTORE_SAFE_STATE)]
    manual_schema = hass.services.schemas[(DOMAIN, SERVICE_SET_MANUAL_HVAC_OVERRIDE)]

    for schema, data in [
        (restore_schema, {ATTR_REASON: "token abc123"}),
        (manual_schema, {ATTR_DURATION_MINUTES: 15, ATTR_REASON: "contains secret token"}),
        (restore_schema, {ATTR_REASON: "x" * 81}),
    ]:
        try:
            schema(data)
        except Exception as err:  # noqa: BLE001 - assert schema rejects unsafe service data.
            assert "reason must be a compact redacted reason code" in str(err)
        else:
            raise AssertionError("Unsafe reason text was accepted")


def test_run_preflight_returns_active_mode_readiness_without_scheduling_work() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    assert response["ok"] is True
    assert response["active_control_ready"] is True
    assert response["mode"] == {
        "planner_enabled": False,
        "dry_run": True,
        "safe_first_run_mode": True,
        "active_mode_requested": False,
    }
    assert response["recorder"] == {"available": True}
    assert response["audit"]["last_outcome"]["action_id"] == "restore_safe_state"
    assert hass.created_tasks == []


def test_run_preflight_reports_missing_entities() -> None:
    coordinator = _coordinator()
    coordinator.entry.data["ev_charger_entity"] = "input_boolean.missing_stop"
    coordinator.entry.options["planner_enabled"] = True
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    assert response["ok"] is False
    assert "input_boolean.missing_stop" in response["entities"]["missing"]
    assert response["services"]["unavailable"] == []
    checks = {check["check"]: check for check in response["checks"]}
    assert "input_boolean.missing_stop" in checks["configured_entities_available"]["message"]
    assert checks["configured_services_available"]["ok"] is True


def test_run_preflight_ignores_retired_buttons_when_switch_is_configured() -> None:
    coordinator = _coordinator()
    coordinator.entry.data["ev_smart_charging_start_entity"] = "button.ev_start"
    coordinator.entry.data["ev_smart_charging_stop_entity"] = "button.ev_stop"
    hass = FakeHass(coordinator)
    hass.states.values["button.ev_start"] = "unknown"
    hass.states.values["button.ev_stop"] = "unknown"
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    checks = {check["check"]: check for check in response["checks"]}
    assert checks["configured_entities_available"]["ok"] is True
    assert response["entities"]["unavailable"] == []
    assert response["discovery"]["ev"]["supported"] is True


def test_run_preflight_reports_production_gate_reasons() -> None:
    coordinator = _coordinator()
    coordinator.entry.options["ev_control_enabled"] = False
    coordinator.store.data["production"] = {
        "armed": False,
        "dry_run_ready_cycles": 1,
    }
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    checks = {check["check"]: check for check in response["checks"]}
    assert response["ok"] is False
    assert checks["dry_run_evidence_complete"]["ok"] is False
    assert "1/3 healthy dry-run cycles" in checks["dry_run_evidence_complete"]["message"]
    assert checks["production_control_armed"]["ok"] is False
    assert "has not been armed" in checks["production_control_armed"]["message"]


def test_run_preflight_supports_ev_only_control() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",
        },
        ev_control_enabled=True,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["control_areas"]["required"] == ["ev"]
    assert response["production"]["required_control_areas"] == ["ev"]
    assert response["discovery"]["hvac"]["supported"] is False
    assert response["discovery"]["enphase"]["supported"] is False


def test_run_preflight_blocks_keep_on_without_persistent_control() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_start_entity": "input_boolean.ev_start",
        },
        ev_control_enabled=True,
        **{CONF_EV_KEEP_CHARGER_ON: True},
    )

    response = _run_preflight(coordinator)

    checks = {check["check"]: check for check in response["checks"]}
    assert response["ok"] is False
    assert response["discovery"]["ev"]["supported"] is False
    assert "ev_keep_on_requires_stateful_control" in response["discovery"]["ev"]["issues"]
    assert checks["required_control_areas_supported"]["ok"] is False


def test_run_preflight_accepts_keep_on_with_persistent_control() -> None:
    coordinator = _partial_coordinator(
        {"ev_charger_entity": "input_boolean.ev_start"},
        ev_control_enabled=True,
        **{CONF_EV_KEEP_CHARGER_ON: True},
    )

    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["discovery"]["ev"]["supported"] is True


def test_run_preflight_blocks_keep_on_with_unavailable_persistent_control() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "switch.missing_charger",
        },
        ev_control_enabled=True,
        **{CONF_EV_KEEP_CHARGER_ON: True},
    )

    response = _run_preflight(coordinator)

    assert response["ok"] is False
    assert response["discovery"]["ev"]["supported"] is False
    assert (
        "ev_keep_on_control_unavailable"
        in response["discovery"]["ev"]["issues"]
    )
    assert response["discovery"]["ev"]["details"]["persistent_control"] == {
        "entity_id": "switch.missing_charger",
        "available": False,
        "stateful": True,
    }


def test_run_preflight_keeps_unavailable_ai_configuration_advisory() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",

            "ai_task_entity": "ai_task.missing",
            "ai_advisor_service": "ai_task.generate_data",
        },
        ev_control_enabled=True,
        ai_enabled=True,
    )

    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert "ai_task.missing" not in response["entities"]["configured"]
    assert "ai_task.generate_data" not in response["services"]["configured"]
    assert response["discovery"]["ai"]["supported"] is False
    assert "ai_task_entity_unavailable" in response["discovery"]["ai"]["issues"]


def test_run_preflight_blocks_control_when_vehicle_target_is_unavailable() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",

            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
        },
        ev_control_enabled=True,
    )
    hass = FakeHass(coordinator)
    hass.states.values["sensor.ev_target"] = "unavailable"
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    checks = {check["check"]: check for check in response["checks"]}
    assert response["ok"] is False
    assert checks["configured_entities_available"]["ok"] is False
    assert response["entities"]["unavailable"] == ["sensor.ev_target"]
    assert response["entities"]["advisory_unavailable"] == []
    assert response["entities"]["available_count"] == 3
    assert response["discovery"]["ev"]["supported"] is True


def test_run_preflight_supports_enphase_only_control() -> None:
    coordinator = _partial_coordinator(
        {
            "enphase_profile_entity": "select.enphase_profile",
            "enphase_ai_profile": "AI Optimisation",
        },
        enphase_control_enabled=True,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["control_areas"]["required"] == ["enphase"]
    assert response["services"]["missing"] == []


def test_run_preflight_supports_hvac_only_control() -> None:
    coordinator = _partial_coordinator(
        {"daikin_climate_entity": "climate.daikin"},
        climate_control_enabled=True,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["control_areas"]["required"] == ["hvac"]
    assert response["production"]["ready_to_arm"] is True


def test_run_preflight_blocks_enabled_but_unconfigured_control() -> None:
    response = _run_preflight(_partial_coordinator({}, ev_control_enabled=True))

    assert response["ok"] is False
    assert response["control_areas"]["required"] == ["ev"]
    assert response["control_areas"]["details"]["ev"]["configured"] is False
    assert response["discovery"]["ev"]["supported"] is False


def test_run_preflight_ignores_entities_for_disabled_control_areas() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",

            "daikin_climate_entity": "climate.missing",
        },
        ev_control_enabled=True,
        climate_control_enabled=False,
    )

    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["control_areas"]["required"] == ["ev"]
    assert "climate.missing" not in response["entities"]["configured"]
    assert response["entities"]["missing"] == []


def test_run_preflight_no_control_dry_run_treats_discovery_as_advisory() -> None:
    coordinator = _partial_coordinator(
        {"haeo_optimize_service": "retired.value"},
        planner_enabled=False,
        dry_run=True,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is False
    assert response["control_areas"]["configured"] == []
    assert response["control_areas"]["required"] == []
    assert response["services"]["configured"] == []
    assert response["production"]["ready_to_arm"] is False
    checks = {check["check"]: check for check in response["checks"]}
    assert checks["required_control_areas_supported"]["ok"] is True
    assert "advisory" in checks["required_control_areas_supported"]["message"]


def test_run_preflight_isolates_a_mixed_unsupported_enabled_area() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",

            "daikin_climate_entity": "climate.missing",
        },
        ev_control_enabled=True,
        climate_control_enabled=True,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is True
    assert response["control_areas"]["required"] == ["ev", "hvac"]
    assert response["control_areas"]["ready"] == ["ev"]
    assert response["control_areas"]["blocked"] == ["hvac"]
    assert response["discovery"]["ev"]["supported"] is True
    assert response["discovery"]["hvac"]["supported"] is False
    checks = {check["check"]: check for check in response["checks"]}
    assert checks["required_control_areas_supported"]["ok"] is True
    assert "hvac" in checks["required_control_areas_supported"]["message"]


def test_run_preflight_ignores_retired_optimizer_configuration() -> None:
    coordinator = _partial_coordinator(
        {"haeo_optimize_service": "retired.value"},
        planner_enabled=True,
        dry_run=False,
    )
    response = _run_preflight(coordinator)

    assert response["ok"] is False
    assert response["control_areas"]["required"] == []
    assert response["services"]["configured"] == []


def test_run_preflight_separates_historical_evidence_from_current_safety() -> None:
    coordinator = _coordinator()
    coordinator.data.health = InputHealth.UNSAFE
    coordinator.data.status = "unsafe"
    coordinator.data.confidence = 0.0
    coordinator.data.estimated_cost_horizon_hours = 16.0

    response = _run_preflight(coordinator)

    assert response["production"]["dry_run_evidence_complete"] is True
    assert response["production"]["ready_to_arm"] is True
    assert response["safe_to_activate_now"] is False
    assert response["active_control_ready"] is False
    assert response["current_plan"]["healthy"] is False


def test_run_preflight_accepts_degraded_plan_for_asset_specific_execution() -> None:
    coordinator = _coordinator()
    coordinator.data.health = InputHealth.DEGRADED
    coordinator.data.input_issues = ["ev_soc_unavailable"]
    coordinator.data.confidence = 0.65

    response = _run_preflight(coordinator)

    assert response["current_plan"]["healthy"] is False
    assert response["current_plan"]["input_health_safe"] is True
    assert response["current_plan"]["safe"] is True
    assert response["safe_to_activate_now"] is True


def test_run_preflight_requires_a_confidence_eligible_ready_area() -> None:
    coordinator = _partial_coordinator(
        {
            "ev_charger_entity": "input_boolean.ev_start",
        },
        ev_control_enabled=True,
    )
    coordinator.data.health = InputHealth.DEGRADED
    coordinator.data.confidence = 0.4
    coordinator.data.confidence_breakdown = {
        "tariff": 0.8,
        "solar": 0.4,
        "load": 0.8,
        "climate": 0.8,
        "ev": 0.8,
        "enphase": 0.8,
    }

    response = _run_preflight(coordinator)

    assert response["current_plan"]["safe"] is True
    assert response["control_areas"]["ready"] == ["ev"]
    assert response["control_areas"]["confidence_eligible"] == []
    assert response["control_areas"]["confidence_blocked"] == ["ev"]
    assert response["safe_to_activate_now"] is False
    checks = {check["check"]: check for check in response["checks"]}
    assert checks["control_area_confidence_eligible"]["ok"] is False


def test_run_preflight_rejects_unclassified_plan_health() -> None:
    coordinator = _coordinator()
    coordinator.data.health = "mystery"

    response = _run_preflight(coordinator)

    assert response["current_plan"]["input_health_safe"] is False
    assert response["current_plan"]["safe"] is False
    assert response["safe_to_activate_now"] is False


def test_run_preflight_scopes_unavailable_occupancy_to_hvac() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    hass.states.values["person.home"] = "unavailable"
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    response = asyncio.run(handler(FakeCall({})))

    assert response["control_areas"]["ready"] == ["ev", "enphase"]
    assert response["control_areas"]["blocked"] == ["hvac"]
    assert response["safe_to_activate_now"] is True


def test_run_preflight_ignores_retired_safety_bypass() -> None:
    coordinator = _coordinator()
    coordinator.entry.options[CONF_BYPASS_SAFETY_GATES] = True
    coordinator.data.health = InputHealth.UNSAFE
    coordinator.data.status = "unsafe"
    coordinator.store.data["control_pause"] = {
        "active": True,
        "until": datetime.now(UTC) + timedelta(minutes=10),
        "assets": ["all"],
    }

    response = _run_preflight(coordinator)

    assert response["safety_gates_bypassed"] is False
    assert response["safe_to_activate_now"] is False
    assert response["active_control_ready"] is False
    assert any(check["blocking"] for check in response["checks"])


def test_run_preflight_requires_eight_usable_priced_hours() -> None:
    coordinator = _coordinator()
    coordinator.data.estimated_cost_horizon_hours = 7.5

    response = _run_preflight(coordinator)

    assert response["safe_to_activate_now"] is False
    assert response["current_plan"]["adequate_coverage"] is False
    assert response["current_plan"]["required_optimization_horizon_hours"] == 8.0


def test_run_preflight_accepts_full_configured_horizon_when_shorter_than_eight_hours() -> None:
    coordinator = _coordinator()
    coordinator.data.horizon_hours = 4
    coordinator.data.estimated_cost_horizon_hours = 4.0

    response = _run_preflight(coordinator)

    assert response["safe_to_activate_now"] is True
    assert response["active_control_ready"] is True
    assert response["current_plan"]["required_optimization_horizon_hours"] == 4.0


def test_run_preflight_rejects_stale_or_unconfirmed_plan() -> None:
    coordinator = _coordinator()
    coordinator.data.created_at -= timedelta(hours=1)
    stale = _run_preflight(coordinator)
    coordinator = _coordinator()
    coordinator.last_refresh_metadata["succeeded"] = False
    failed = _run_preflight(coordinator)

    assert stale["safe_to_activate_now"] is False
    assert stale["current_plan"]["fresh"] is False
    assert failed["safe_to_activate_now"] is False
    assert failed["current_plan"]["last_refresh_succeeded"] is False


def test_run_preflight_isolates_asset_pause_and_preserves_evidence_across_device_selection() -> None:
    coordinator = _coordinator()
    coordinator.store.data["control_pause"] = {
        "active": True,
        "until": datetime.now(UTC) + timedelta(minutes=10),
        "assets": ["ev"],
    }
    paused = _run_preflight(coordinator)
    coordinator = _coordinator()
    coordinator.entry.options["climate_control_enabled"] = False
    changed = _run_preflight(coordinator)

    assert paused["safe_to_activate_now"] is True
    assert paused["control_areas"]["paused"] == ["ev"]
    assert paused["control_areas"]["available"] == ["hvac", "enphase"]
    assert {item["check"]: item for item in paused["checks"]}["control_not_paused"]["ok"] is True
    assert changed["production"]["dry_run_evidence_complete"] is True
    assert changed["production"]["dry_run_evidence_fingerprint_matches"] is True
    assert changed["safe_to_activate_now"] is True
    checks = {item["check"]: item for item in changed["checks"]}
    assert checks["production_gate_ready"]["deprecated_alias_for"] == "dry_run_evidence_complete"


def test_preflight_options_override_does_not_mutate_entry_options() -> None:
    coordinator = _coordinator()

    report = build_preflight_report(
        FakeHass(coordinator),
        coordinator,
        options_override={"climate_control_enabled": False},
    )

    assert report["production"]["device_controls"]["climate"] is False
    assert coordinator.entry.options["climate_control_enabled"] is True


def test_preflight_blocks_active_readiness_when_recorder_is_missing_for_load_model() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    hass.config.components = set()

    report = build_preflight_report(hass, coordinator)

    recorder_check = {item["check"]: item for item in report["checks"]}["recorder_available"]
    assert recorder_check == {
        "check": "recorder_available",
        "ok": False,
        "blocking": True,
        "message": "Recorder is not detected.",
    }
    assert report["active_control_ready"] is False


def test_run_preflight_fails_closed_for_missing_and_malformed_production_state() -> None:
    coordinator = _coordinator()
    coordinator.store.data.pop("production")
    missing = _run_preflight(coordinator)
    coordinator.store.data["production"] = {
        "armed": "true",
        "dry_run_ready_cycles": "3",
        "dry_run_evidence_fingerprint": production_evidence_fingerprint(coordinator.entry.data, coordinator.options),
    }
    malformed = _run_preflight(coordinator)
    coordinator.store.data["production"] = "corrupt"
    corrupt = _run_preflight(coordinator)

    for report in (missing, malformed, corrupt):
        assert report["active_control_ready"] is False
        assert report["production"]["armed"] is False
        assert report["production"]["dry_run_ready_cycles"] == 0
        assert report["production"]["dry_run_evidence_complete"] is False


def test_run_preflight_rejects_truthy_string_safety_options() -> None:
    coordinator = _coordinator()
    coordinator.entry.options.update(
        {
            "planner_enabled": "true",
            "dry_run": "false",
            "ev_control_enabled": "true",
            "climate_control_enabled": "true",
            "enphase_control_enabled": "true",
        }
    )

    report = _run_preflight(coordinator)

    assert report["mode"] == {
        "planner_enabled": False,
        "dry_run": True,
        "safe_first_run_mode": True,
        "active_mode_requested": False,
    }
    assert report["control_areas"]["required"] == []
    assert report["production"]["device_controls"] == {
        "ev": False,
        "climate": False,
        "enphase": False,
        "enphase_export_limit": False,
    }


def test_production_evidence_survives_mode_and_advisory_toggles_only() -> None:
    entry_data = {
        "ev_charger_entity": "button.ev_start",
        "haeo_optimize_service": "retired.value",
        "ai_task_entity": "ai_task.local",
    }
    options = {
        "ev_control_enabled": True,
        "planner_enabled": True,
        "dry_run": True,
        "ai_enabled": False,
        "ai_timeout_seconds": 10,
        "default_ready_by": "07:00",
        "command_rate_limit_seconds": 60,
        "ev_connected_helper": False,
    }
    original = production_evidence_fingerprint(entry_data, options)
    active = production_evidence_fingerprint(
        {**entry_data, "ai_task_entity": "ai_task.replaced"},
        {
            **options,
            "planner_enabled": False,
            "dry_run": False,
            "ev_control_enabled": False,
            "climate_control_enabled": True,
            "enphase_control_enabled": True,
            "ai_enabled": True,
            "ai_timeout_seconds": 30,
            "default_ready_by": "23:45",
            "ev_connected_helper": True,
        },
    )
    changed_policy = production_evidence_fingerprint(entry_data, {**options, "command_rate_limit_seconds": 120})
    changed_load_grace = production_evidence_fingerprint(
        entry_data,
        {**options, CONF_HOUSEHOLD_LOAD_OUTAGE_GRACE_MINUTES: 10},
    )

    assert active == original
    assert changed_policy != original
    assert changed_load_grace != original


def test_production_evidence_changes_with_household_load_mapping() -> None:
    options = {"ev_control_enabled": False}

    first = production_evidence_fingerprint({CONF_HOUSEHOLD_LOAD: "sensor.house_a"}, options)
    second = production_evidence_fingerprint({CONF_HOUSEHOLD_LOAD: "sensor.house_b"}, options)

    assert first != second


def test_export_support_bundle_returns_preflight_and_diagnostics() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    handler = hass.services.handlers[(DOMAIN, SERVICE_EXPORT_SUPPORT_BUNDLE)]
    response = asyncio.run(handler(FakeCall({})))

    assert response["preflight"]["ok"] is True
    assert response["diagnostics"]["recent_audit"][0]["action_id"] == "restore_safe_state"


def test_services_raise_translated_error_for_missing_config_entry() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    hass.config_entries.async_entries = lambda domain: []
    asyncio.run(async_setup(hass, {}))

    for service in (SERVICE_REPLAN, SERVICE_RUN_PREFLIGHT, SERVICE_EXPORT_SUPPORT_BUNDLE):
        with pytest.raises(ServiceValidationError) as error:
            asyncio.run(hass.services.handlers[(DOMAIN, service)](FakeCall({})))
        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "no_config_entry"


def test_services_require_and_honor_config_entry_id_with_multiple_planners() -> None:
    first = _coordinator("entry-1")
    second = _coordinator("entry-2")
    hass = FakeHass(first)
    hass.config_entries.async_entries = lambda domain: [
        type("Entry", (), {"entry_id": "entry-1", "runtime_data": first})(),
        type("Entry", (), {"entry_id": "entry-2", "runtime_data": second})(),
    ]
    asyncio.run(async_setup(hass, {}))
    handler = hass.services.handlers[(DOMAIN, SERVICE_REPLAN)]

    with pytest.raises(ServiceValidationError) as ambiguous:
        asyncio.run(handler(FakeCall({})))
    assert ambiguous.value.translation_key == "config_entry_required"

    asyncio.run(handler(FakeCall({ATTR_CONFIG_ENTRY_ID: "entry-2"})))

    assert first.awaited == []
    assert second.awaited == [("replan", None)]

    with pytest.raises(ServiceValidationError) as missing:
        asyncio.run(handler(FakeCall({ATTR_CONFIG_ENTRY_ID: "missing"})))
    assert missing.value.translation_key == "config_entry_not_found"


def test_restore_service_raises_translated_error_when_restore_is_incomplete() -> None:
    coordinator = _coordinator()

    async def failed_restore(reason: str) -> SimpleNamespace:
        return SimpleNamespace(result=OutcomeResult.FAILED, reason="ev_restore_failed:unavailable")

    coordinator.async_restore_safe_state = failed_restore
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))

    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(hass.services.handlers[(DOMAIN, SERVICE_RESTORE_SAFE_STATE)](FakeCall({})))

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "restore_safe_state_failed"
    assert error.value.translation_placeholders == {"reason": "ev_restore_failed:unavailable"}


def test_pause_control_schema_validates_asset_duration_and_reason() -> None:
    coordinator = _coordinator()
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    schema = hass.services.schemas[(DOMAIN, SERVICE_PAUSE_CONTROL)]

    assert schema({ATTR_DURATION_MINUTES: "5", ATTR_ASSET: "enphase", ATTR_REASON: "prod_pause"}) == {
        ATTR_DURATION_MINUTES: 5,
        ATTR_ASSET: "enphase",
        ATTR_REASON: "prod_pause",
    }
    try:
        schema({ATTR_DURATION_MINUTES: 5, ATTR_ASSET: "solar"})
    except Exception as err:  # noqa: BLE001 - assert schema rejects invalid service data.
        assert "value must be one of" in str(err)
    else:
        raise AssertionError("Invalid pause asset was accepted")


def _coordinator(entry_id: str = "entry-1") -> EnergyPlannerCoordinator:
    now = datetime.now(UTC)
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.awaited = []
    coordinator.entry = type(
        "Entry",
        (),
        {
            "entry_id": entry_id,
            "data": {
                "amber_import_price_entity": "sensor.import_price",
                "amber_export_price_entity": "sensor.export_price",
                "pv_forecast_entity": "sensor.pv_forecast",
                CONF_HOUSEHOLD_LOAD: "sensor.baseline_load",
                "battery_soc_entity": "sensor.battery_soc",
                "enphase_profile_entity": "select.enphase_profile",
                "enphase_profile_control_service": "select.select_option",
                "enphase_ai_profile": "AI Optimisation",
                "daikin_climate_entity": "climate.daikin",
                "climate_target_low_entity": "input_number.climate_low",
                "climate_target_high_entity": "input_number.climate_high",
                "person_entities": "person.home",
                "ev_charger_entity": "input_boolean.ev_start",

                CONF_EV_SOC: "sensor.ev_soc",
                CONF_EV_CHARGING: "binary_sensor.ev_charging",
                CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
                "ai_advisor_service": "fake_ai.advice",
            },
            "options": {
                "ev_control_enabled": True,
                "climate_control_enabled": True,
                "enphase_control_enabled": True,
            },
        },
    )()
    coordinator.entry.runtime_data = coordinator
    coordinator.data = EnergyPlan(
        plan_id="current-plan",
        created_at=now,
        horizon_hours=12,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.DRY_RUN,
        summary="healthy dry-run",
        confidence=0.9,
        confidence_breakdown={
            "tariff": 0.9,
            "solar": 0.9,
            "load": 0.9,
            "climate": 0.9,
            "ev": 0.9,
            "enphase": 0.9,
        },
        estimated_daily_cost=2.0,
        estimated_cost_horizon_hours=12.0,
        actions=[],
        preview=[],
    )
    coordinator.store = type(
        "Store",
        (),
        {
            "data": {
                "execution_audit": [
                    {
                        "attempted_at": "2026-06-27T00:00:00+00:00",
                        "plan_id": "manual",
                        "action_id": "restore_safe_state",
                        "result": "restored",
                        "reason": "manual_service_call",
                        "service_target": "restore_safe_state",
                    }
                ],
                "production": {
                    "armed": True,
                    "dry_run_ready_cycles": 3,
                    "acknowledged_at": "2026-06-27T00:00:00+00:00",
                },
                "control_pause": {},
            }
        },
    )()
    coordinator.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
        coordinator.entry.data,
        coordinator.options,
    )
    coordinator.last_refresh_metadata = {
        "succeeded": True,
        "completed_at": now,
        "duration_ms": 10.0,
    }

    async def replan() -> None:
        coordinator.awaited.append(("replan", None))

    async def restore(reason: str) -> SimpleNamespace:
        coordinator.awaited.append(("restore", reason))
        return SimpleNamespace(result=OutcomeResult.RESTORED, reason=reason)

    async def ready_by(value: str) -> None:
        coordinator.awaited.append(("ready_by", value))

    async def manual_override(duration: int, reason: str) -> None:
        coordinator.awaited.append(("manual_override", (duration, reason)))

    async def arm(reason: str) -> None:
        coordinator.awaited.append(("arm", reason))

    async def disarm(reason: str) -> None:
        coordinator.awaited.append(("disarm", reason))

    async def pause(duration: int, reason: str, asset: str) -> None:
        coordinator.awaited.append(("pause", (duration, reason, asset)))

    async def resume(reason: str) -> None:
        coordinator.awaited.append(("resume", reason))

    coordinator.async_request_replan = replan
    coordinator.async_restore_safe_state = restore
    coordinator.async_set_ready_by = ready_by
    coordinator.async_set_manual_hvac_override = manual_override
    coordinator.async_arm_production_control = arm
    coordinator.async_operator_arm_production_control = arm
    coordinator.async_disarm_production_control = disarm
    coordinator.async_operator_disarm_production_control = disarm
    coordinator.async_pause_control = pause
    coordinator.async_resume_control = resume
    return coordinator


def _partial_coordinator(data: dict[str, Any], **options: Any) -> EnergyPlannerCoordinator:
    """Return an armed coordinator with only the requested control surfaces."""
    coordinator = _coordinator()
    if options.get("ev_control_enabled"):
        data = {
            CONF_EV_SOC: "sensor.ev_soc",
            CONF_EV_CHARGING: "binary_sensor.ev_charging",
            CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.ev_target",
            **data,
        }
    coordinator.entry.data = dict(data)
    coordinator.entry.options = {
        "ev_control_enabled": False,
        "climate_control_enabled": False,
        "enphase_control_enabled": False,
        **options,
    }
    coordinator.store.data["production"]["dry_run_evidence_fingerprint"] = production_evidence_fingerprint(
        coordinator.entry.data,
        coordinator.options,
    )
    return coordinator


def _run_preflight(coordinator: EnergyPlannerCoordinator) -> dict[str, Any]:
    """Register and invoke the preflight service for a coordinator."""
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    handler = hass.services.handlers[(DOMAIN, SERVICE_RUN_PREFLIGHT)]
    return asyncio.run(handler(FakeCall({})))


def test_resume_climate_service_returns_remaining_blocker():
    coordinator = _coordinator()
    async def resume():
        return {"status": "blocked", "reason": "climate_daily_action_cap_reached"}
    coordinator.async_resume_climate_planning = resume
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    result = asyncio.run(hass.services.handlers[(DOMAIN, "resume_climate_planning")](FakeCall({})))
    assert result["reason"] == "climate_daily_action_cap_reached"


def test_charge_now_services_validate_duration_and_surface_rejections() -> None:
    from unittest.mock import AsyncMock

    import probatio as vol
    import pytest
    from homeassistant.exceptions import HomeAssistantError

    coordinator = _coordinator()
    coordinator.async_charge_now = AsyncMock(return_value=SimpleNamespace(applied=True))
    coordinator.async_cancel_charge_now = AsyncMock(return_value=SimpleNamespace(applied=True))
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    schema = hass.services.schemas[(DOMAIN, "charge_now")]
    handler = hass.services.handlers[(DOMAIN, "charge_now")]
    assert schema({})[ATTR_DURATION_MINUTES] == 60
    for minutes in [0, 241]:
        with pytest.raises(vol.Invalid):
            schema({ATTR_DURATION_MINUTES: minutes})
    assert asyncio.run(handler(FakeCall(schema({ATTR_DURATION_MINUTES: 30})))) == {
        "status": "charging", "duration_minutes": 30}
    coordinator.async_charge_now.return_value = SimpleNamespace(applied=False, reason="ev_grid_projection_unsafe")
    with pytest.raises(HomeAssistantError, match="blocked"):
        asyncio.run(handler(FakeCall(schema({}))))
    cancel = hass.services.handlers[(DOMAIN, "cancel_charge_now")]
    asyncio.run(cancel(FakeCall({})))
    coordinator.async_cancel_charge_now.return_value = SimpleNamespace(applied=False, reason="ev_stop_not_confirmed")
    with pytest.raises(HomeAssistantError, match="confirmed stopped"):
        asyncio.run(cancel(FakeCall({})))


def test_control_fingerprint_normalizes_legacy_switch_and_ignores_retired_endpoints() -> None:
    from custom_components.ha_energy_planner.preflight import production_evidence_fingerprint
    canonical = {"ev_charger_entity": "switch.charger"}
    legacy = {"ev_smart_charging_entity": "switch.charger",
              "ev_charger_start_entity": "button.retired", "ev_smart_charging_stop_entity": "button.retired"}
    # Legacy primary names remain compatible; retired command mappings have no authority.
    assert production_evidence_fingerprint(legacy, {}) == production_evidence_fingerprint(
        {**canonical, "ev_smart_charging_entity": "switch.charger"}, {})


def test_charge_now_vehicle_refusal_returns_expected_waiting_status():
    from unittest.mock import AsyncMock

    from custom_components.ha_energy_planner.ev_adapter import EVCommandResult
    coordinator = _coordinator()
    coordinator.async_charge_now = AsyncMock(return_value=EVCommandResult(False, "ev_vehicle_suspended", {}, {}))
    hass = FakeHass(coordinator)
    asyncio.run(async_setup(hass, {}))
    handler = hass.services.handlers[(DOMAIN, "charge_now")]
    assert asyncio.run(handler(FakeCall({ATTR_DURATION_MINUTES: 30}))) == {
        "status": "waiting_for_vehicle", "reason": "ev_vehicle_suspended"}
