"""Tests for Energy Planner sensor entities."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory, UnitOfPower, UnitOfTime
from homeassistant.core import CoreState
from homeassistant.helpers import entity_registry

from custom_components.ha_energy_planner import plan_presentation as presentation_module
from custom_components.ha_energy_planner import sensor as sensor_module
from custom_components.ha_energy_planner import thermal_learning
from custom_components.ha_energy_planner.climate_models import MAX_OBSERVATIONS
from custom_components.ha_energy_planner.const import HVAC_DRY_ZONE_TARGETS_ABSENT
from custom_components.ha_energy_planner.coordinator import _material_plan_fingerprint
from custom_components.ha_energy_planner.entity import RECORDER_STATE_ATTRIBUTES_TARGET_BYTES
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    EnergyPlan,
    InputHealth,
    PlanAction,
    PlannerMode,
)
from custom_components.ha_energy_planner.sensor import SENSORS, PlannerSensor


def test_battery_sensor_metadata() -> None:
    descriptions = {description.key: description for description in SENSORS}
    status = descriptions["battery_optimisation"]
    assert status.device_class == SensorDeviceClass.ENUM
    assert descriptions["battery_forecast_benefit"].device_class == SensorDeviceClass.MONETARY
    root = Path(sensor_module.__file__).parent
    for source in (root / "strings.json", *(root / "translations").glob("en*.json")):
        states = json.loads(source.read_text())["entity"]["sensor"]["battery_optimisation"]["state"]
        assert set(status.options) == set(states)


def test_sensors_expose_safe_empty_values_without_plan() -> None:
    coordinator = _coordinator(None)
    values = {description.key: description.value_fn(coordinator) for description in SENSORS}
    attrs = {description.key: description.attrs_fn(coordinator) for description in SENSORS}

    assert values == {
        "battery_optimisation": "disabled",
        "battery_forecast_benefit": None,
        "ev_charging_status": "Waiting for charging evidence",
        "recovery": "No recovery pending",
        "mode": "review",
        "current_state": "No controls configured",
        "next_actions": "Unknown",
        "load_forecast_coverage_score": None,
        "decision_summary": "Unknown",
        "plan_health": None,
        "current_load_forecast": None,
        "planning_duration": None,
    }
    assert attrs["current_state"] == {
        "mode": "Unknown",
        "health": "Unknown",
        "controlled_assets": [],
    }
    assert attrs["next_actions"] == {"actions": []}
    assert attrs["load_forecast_coverage_score"] == {
        "required_threshold_percent": 90.0,
        "meets_threshold": None,
        "score_source": "unavailable",
        "score_evaluated_at": None,
        "active_model_score_percent": None,
        "bypass_enabled": False,
        "bypass_applied_to_model": False,
        "model_status": "unknown",
        "quality_failures": [],
    }
    assert attrs["decision_summary"] == {}
    assert attrs["plan_health"] == {}
    assert attrs["current_load_forecast"] == {}
    assert attrs["planning_duration"] == {}

    coordinator.data = _plan()
    assert next(item for item in SENSORS if item.key == "next_actions").value_fn(coordinator) == (
        "No controls configured"
    )

    enabled_without_actuator = _coordinator(_plan(), options={"climate_control_enabled": True})
    assert (
        next(item for item in SENSORS if item.key == "current_state").value_fn(enabled_without_actuator)
        == "No controls configured"
    )


def test_mode_sensor_exposes_operational_control_mode() -> None:
    description = next(item for item in SENSORS if item.key == "mode")
    review = _coordinator(
        _plan(),
        options={"planner_enabled": True, "dry_run": True},
        store_data={"production": {"armed": True}},
    )
    active = _coordinator(
        _plan(),
        options={"planner_enabled": True, "dry_run": False},
        store_data={"production": {"armed": True}},
    )

    assert description.device_class == SensorDeviceClass.ENUM
    assert description.options == ["review", "recovery", "active", "active_partial", "active_forced",
                                   "active_forced_partial", "recovery_forced"]
    assert description.value_fn(review) == "review"
    assert description.value_fn(active) == "active"

    active.effective_control = False
    assert active.active_control is True
    assert description.value_fn(active) == "review"


@pytest.mark.parametrize("key", ["current_state", "next_actions"])
@pytest.mark.parametrize("plan_ready", [False, True])
def test_state_sensor_exposes_dry_mode_zones(monkeypatch: pytest.MonkeyPatch, key: str, plan_ready: bool) -> None:
    head, zone, unavailable = "climate.daikin", "climate.daikin_zone_temperature", "climate.daikin_other"
    registered = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone), registered)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    states = {
        head: SimpleNamespace(state="dry", attributes={"temperature": 17}),
        zone: SimpleNamespace(state="dry", attributes={"zone_id": 0}),
        unavailable: SimpleNamespace(state="unavailable", attributes={"zone_id": 1}),
    }
    coordinator = _coordinator(
        _plan() if plan_ready else None,
        options={"climate_control_enabled": True, "hvac_precondition_configured_zones_only": True},
        entry_data={"daikin_climate_entity": head, "climate_zone_entities": [zone, unavailable]},
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
    )

    description = next(item for item in SENSORS if item.key == key)
    capability = description.attrs_fn(coordinator)["climate_capability"]
    assert capability["available"] is False
    assert capability["issues"] == ["climate_zone_unavailable", HVAC_DRY_ZONE_TARGETS_ABSENT]
    assert capability["unavailable_zones"] == [unavailable]
    assert capability["zone_targets_absent_in_dry_mode"] == [zone]
    assert capability["zone_targets_unavailable"] == []


@pytest.mark.parametrize("oversized_target", [2**64, 10**5000], ids=["past-recorder-range", "past-json-digit-limit"])
def test_current_state_publishes_dry_zones_with_oversized_target(
    monkeypatch: pytest.MonkeyPatch, oversized_target: int,
) -> None:
    head, zone, faulted = "climate.daikin", "climate.bedroom", "climate.main"
    native = SimpleNamespace(platform="daikin", config_entry_id="daikin", device_id="airbase")
    registry = dict.fromkeys((head, zone, faulted), native)
    monkeypatch.setattr(entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=registry.get))
    states = {
        head: SimpleNamespace(state="dry", attributes={"temperature": 17}),
        zone: SimpleNamespace(state="dry", attributes={"zone_id": 0}),
        faulted: SimpleNamespace(state="dry", attributes={"zone_id": 1, "temperature": oversized_target}),
    }
    coordinator = _coordinator(
        _plan(),
        options={"climate_control_enabled": True, "hvac_precondition_configured_zones_only": True},
        entry_data={"daikin_climate_entity": head, "climate_zone_entities": [zone, faulted]},
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
    )
    description = next(item for item in SENSORS if item.key == "current_state")
    attrs = PlannerSensor(coordinator, description).extra_state_attributes

    assert attrs["climate_capability"]["zone_targets_unavailable"] == [faulted]
    assert attrs["climate_capability"]["zone_targets_absent_in_dry_mode"] == [zone]
    live = {row["entity_id"]: row["details"] for row in attrs["controlled_assets"][0]["entities"]}
    assert live[head]["temperature"] == 17
    assert "temperature" not in live[faulted]


def test_current_state_includes_only_reported_climate_temperature_units() -> None:
    fixture = Path(__file__).parent / "fixtures/live_schema/climate_zone_temperatures.json"
    recorded_states = json.loads(fixture.read_text(encoding="utf-8"))["states"]
    head, ranged_zone = "climate.living", "climate.family"
    zones = {
        "climate.legacy": ("heat", {"temperature": 21}),
        "climate.invalid_text": ("heat", {"temperature": 21, "temperature_unit": "W"}),
        "climate.invalid_value": ("heat", {"temperature": 21, "temperature_unit": ["°C"]}),
        "climate.dry": ("dry", {"temperature_unit": "°F", "hvac_action": "drying"}),
        "switch.zone": ("on", {"temperature": 21, "temperature_unit": "°C"}),
    }
    states = {
        head: SimpleNamespace(**recorded_states[head]),
        ranged_zone: SimpleNamespace(**recorded_states[ranged_zone]),
        **{entity_id: SimpleNamespace(state=state, attributes=attrs) for entity_id, (state, attrs) in zones.items()},
    }
    coordinator = _coordinator(
        _plan(device_plans={"climate": {"current_state_label": "Cool (70.0 C)"}}),
        options={"climate_control_enabled": True},
        entry_data={"daikin_climate_entity": head, "climate_zone_entities": [ranged_zone, *zones]},
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
    )

    description = next(item for item in SENSORS if item.key == "current_state")
    sensor = PlannerSensor(coordinator, description)
    assert sensor.native_value == "Climate: Cool (70 °F)"
    attrs = sensor.extra_state_attributes
    live = {row["entity_id"]: row["details"] for row in attrs["controlled_assets"][0]["entities"]}

    assert live == {
        head: {"current_temperature": 70, "temperature": 71, "temperature_unit": "°F", "hvac_action": "cooling"},
        ranged_zone: {"target_temp_low": 68, "target_temp_high": 75, "temperature_unit": "°F"},
        "climate.legacy": {"temperature": 21},
        "climate.invalid_text": {"temperature": 21},
        "climate.invalid_value": {"temperature": 21},
        "climate.dry": {"hvac_action": "drying"},
        "switch.zone": {"temperature": 21},
    }
    states[head].attributes.pop("current_temperature")
    assert sensor.native_value == "Climate: Cool"
    states[head].attributes.pop("temperature")
    states[head].state = "dry"
    states[head].attributes["hvac_action"] = "drying"
    assert sensor.native_value == "Climate: Dry"
    assert sensor.extra_state_attributes["controlled_assets"][0]["entities"][0]["details"] == {"hvac_action": "drying"}


def test_mode_sensor_reports_post_startup_auto_recovery_and_retains_intent() -> None:
    description = next(item for item in SENSORS if item.key == "mode")
    coordinator = _coordinator(
        _plan(),
        options={"planner_enabled": True, "dry_run": False},
        store_data={
            "production": {
                "armed": False,
                "startup_auto_recovery": {
                    "status": "waiting_for_safe",
                    "successful_runs": 0,
                },
            }
        },
        hass=SimpleNamespace(state=CoreState.running),
    )

    assert coordinator.automatic_control_requested is True
    assert coordinator.active_control is False
    for status in sensor_module.STARTUP_AUTO_RECOVERY_ACTIVE_STATUSES:
        coordinator.store.data["production"]["startup_auto_recovery"]["status"] = status
        assert description.value_fn(coordinator) == "recovery"

    coordinator.hass.state = CoreState.starting
    assert description.value_fn(coordinator) == "review"

    coordinator.hass.state = CoreState.running
    coordinator.store.data["production"]["startup_auto_recovery"]["status"] = "recovered"
    assert description.value_fn(coordinator) == "review"


def test_load_forecast_coverage_sensor_exposes_score_threshold_and_bypass() -> None:
    assert sensor_module._load_forecast_coverage_details("invalid") == (
        None,
        "unavailable",
        None,
    )
    coordinator = _coordinator(
        None,
        options={"bypass_safety_gates": True},
        store_data={
            "built_in_load_forecast": {
                "status": "ready",
                "safety_gates_bypassed": True,
                "quality_failures": [],
                "validation": {"upper_coverage": 0.864198},
            }
        },
    )
    description = next(item for item in SENSORS if item.key == "load_forecast_coverage_score")

    assert description.value_fn(coordinator) == 86.4
    assert description.attrs_fn(coordinator) == {
        "required_threshold_percent": 90.0,
        "meets_threshold": False,
        "score_source": "active_model",
        "score_evaluated_at": None,
        "active_model_score_percent": 86.4,
        "bypass_enabled": False,
        "bypass_applied_to_model": True,
        "model_status": "ready",
        "quality_failures": [],
    }
    coordinator.store.data["built_in_load_forecast"]["validation"]["upper_coverage"] = 1.1
    assert description.value_fn(coordinator) is None


def test_load_forecast_coverage_sensor_uses_latest_retained_training_score() -> None:
    coordinator = _coordinator(
        None,
        store_data={
            "built_in_load_forecast": {
                "status": "ready",
                "trained_at": "2026-08-12T00:00:00+00:00",
                "last_attempt_at": "2026-08-12T06:00:00+00:00",
                "last_training_status": "failed",
                "validation": {"upper_coverage": 0.94},
                "last_training_validation": {"upper_coverage": 0.8736},
                "quality_failures": [],
            }
        },
    )
    description = next(item for item in SENSORS if item.key == "load_forecast_coverage_score")

    assert description.value_fn(coordinator) == 87.4
    assert description.attrs_fn(coordinator) == {
        "required_threshold_percent": 90.0,
        "meets_threshold": False,
        "score_source": "latest_training_attempt",
        "score_evaluated_at": "2026-08-12T06:00:00+00:00",
        "active_model_score_percent": 94.0,
        "bypass_enabled": False,
        "bypass_applied_to_model": False,
        "model_status": "ready",
        "quality_failures": [],
    }


def test_diagnostic_decision_and_health_sensors_explain_current_plan() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    action = PlanAction(
        action_id="ev-1",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"charge_kw": 7.0},
        hard_constraints=["grid_import_limit"],
        reason_codes=["least_cost_slots_before_ready_by"],
        expected_cost_delta=-0.4,
        confidence=0.9,
    )
    plan = _plan(actions=[action], input_issues=["weather_entity_unavailable"])
    plan.health = InputHealth.DEGRADED
    plan.decision_audit = {
        "summary": "EV charging uses the lowest-cost feasible slot.",
        "policy_order": ["safety", "cost"],
        "marginal_budget": {"grid_headroom_kw": 4.5},
        "accepted": [{"action_id": "ev-1", "device": "EV", "reason": "lowest cost"}],
    }
    plan.rejected_actions = [{"device": "Climate", "reason": "nobody is home"}]
    coordinator = _coordinator(plan)
    decision = next(item for item in SENSORS if item.key == "decision_summary")
    health = next(item for item in SENSORS if item.key == "plan_health")

    assert decision.entity_category == EntityCategory.DIAGNOSTIC
    assert decision.value_fn(coordinator) == "1 planned, 1 rejected"
    assert decision.attrs_fn(coordinator)["summary"] == ("EV charging uses the lowest-cost feasible slot.")
    assert (
        decision.attrs_fn(coordinator)["planned_actions"][0]["determination"]["accepted_decision"]["reason"]
        == "lowest cost"
    )
    assert decision.attrs_fn(coordinator)["rejected_actions"] == [{"device": "Climate", "reason": "nobody is home"}]

    assert health.device_class == SensorDeviceClass.ENUM
    assert health.options == ["healthy", "degraded", "unsafe"]
    assert health.value_fn(coordinator) == "degraded"
    assert health.attrs_fn(coordinator)["confidence_percent"] == 87.5
    assert health.attrs_fn(coordinator)["issues"] == [
        {
            "code": "weather_entity_unavailable",
            "description": "Weather Entity Unavailable",
        }
    ]
    plan.health = "corrupt"
    assert health.value_fn(coordinator) is None


def test_decision_summary_reads_thermal_history_once(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 11, 24, 6, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(sensor_module.dt_util, "utcnow", lambda: clock[0])
    windows = [
        {
            "at": (now - timedelta(minutes=5 * i)).isoformat(),
            "minutes": 5,
            "rate": 2.0,
            "power": 1.5,
            "regime": "normal",
        }
        for i in reversed(range(thermal_learning.MAX_WINDOWS))
    ]
    sources = {
        f"room_{i}": {
            "regime": "normal",
            "loads_kw": windows,
            "buckets": {mode: {"windows": windows} for mode in ("heat", "cool", "passive")},
        }
        for i in range(8)
    }
    observations = [
        {"at": (now - timedelta(minutes=5 * i)).isoformat(), "provenance": "normal"}
        for i in range(MAX_OBSERVATIONS)
    ]
    coordinator = _coordinator(
        _plan(),
        store_data={"thermal_model": {"sources": sources}, "climate_engine": {"observations": observations}},
    )
    sensor = PlannerSensor(coordinator, next(item for item in SENSORS if item.key == "decision_summary"))
    started = perf_counter()
    attrs = sensor.extra_state_attributes
    elapsed_ms = (perf_counter() - started) * 1000
    with patch.object(thermal_learning, "instant", wraps=thermal_learning.instant) as reads:
        assert sensor.extra_state_attributes == attrs
    print(f"Decision Summary attributes: {elapsed_ms:.3f} ms, {reads.call_count} thermal timestamp reads")
    climate = attrs["climate"]
    assert climate["normal_observation_count"] == MAX_OBSERVATIONS
    assert climate["thermal_learning"]["electrical_load_kw"] == 1.5
    assert climate["thermal_learning"]["sources"]["room_0"]["modes"] == {
        mode: "<truncated>" for mode in ("heat", "cool", "passive")
    }
    # Each stored timestamp plus one last-observation readiness check per mode.
    assert reads.call_count <= len(sources) * (4 * len(windows) + 3)

    clock[0] += timedelta(days=14, seconds=1)
    thermal = sensor.extra_state_attributes["climate"]["thermal_learning"]
    assert thermal["electrical_load_model_ready"] is False
    assert thermal["electrical_load_kw"] is None


def test_current_load_forecast_sensor_exposes_expected_and_conservative_power() -> None:
    plan = _plan()
    coordinator = _coordinator(
        plan,
        store_data={
            "forecast_snapshots": [
                {
                    "plan_id": plan.plan_id,
                    "created_at": "2026-06-27T00:00:00+00:00",
                    "built_in_load_forecast": {
                        "status": "ready",
                        "last_training_history": {"coverage": 0.75},
                        "last_training_quality_failures": ["insufficient_history_coverage"],
                        "model_age_hours": 2.5,
                        "trained_at": "2026-06-26T21:30:00+00:00",
                        "source_entity_id": "sensor.whole_home_power",
                        "first_expected_kw": 1.2345,
                        "first_upper_kw": 1.8,
                        "forecast_coverage": 0.995,
                        "recent_correction_factor": 1.1,
                        "live_source_status": "available",
                        "current_correction_applied": True,
                        "fallback_applied": False,
                        "update_reason": "load_forecast_ready",
                        "quality_failures": [],
                    },
                }
            ]
        },
    )
    description = next(item for item in SENSORS if item.key == "current_load_forecast")

    assert description.icon is None
    assert description.device_class == SensorDeviceClass.POWER
    assert description.native_unit_of_measurement == UnitOfPower.KILO_WATT
    assert description.entity_category == EntityCategory.DIAGNOSTIC
    assert description.value_fn(coordinator) == 1.2345
    assert description.attrs_fn(coordinator) == {
        "plan_id": "plan-1",
        "valid_at": "2026-06-27T00:00:00+00:00",
        "forecast_interval_minutes": 5,
        "conservative_forecast_kw": 1.8,
        "forecast_horizon_coverage_percent": 99.5,
        "model_status": "ready",
        "last_training_history": {"coverage": 0.75},
        "last_training_quality_failures": ["insufficient_history_coverage"],
        "model_age_hours": 2.5,
        "trained_at": "2026-06-26T21:30:00+00:00",
        "source_entity_id": "sensor.whole_home_power",
        "live_source_status": "available",
        "recent_correction_factor": 1.1,
        "current_correction_applied": True,
        "fallback_applied": False,
        "live_source_outage_seconds": None,
        "outage_grace_minutes": None,
        "fallback_status": None,
        "fallback_reason": None,
        "fallback_summary": None,
        "fallback_remaining_seconds": None,
        "update_reason": "load_forecast_ready",
        "quality_failures": [],
    }

    coordinator.store.data["forecast_snapshots"][0]["built_in_load_forecast"]["first_expected_kw"] = float("nan")
    assert description.value_fn(coordinator) is None


def test_planning_duration_sensor_exposes_bounded_refresh_performance() -> None:
    coordinator = _coordinator(_plan())
    coordinator.last_refresh_metadata = {
        "duration_ms": 27.25,
        "succeeded": True,
        "completed_at": datetime(2026, 6, 27, 0, 5, tzinfo=UTC),
        "trigger": "state_change",
        "phases": {"planner_ms": 4.5},
    }
    coordinator.refresh_metrics = {
        "last_duration_ms": 27.25,
        "last_trigger": "state_change",
        "refreshes_last_hour": 8,
        "requested": 12,
        "completed": 10,
        "succeeded": 9,
        "failed": 1,
        "coalesced": 2,
        "fingerprint_skipped": 5,
        "computed": 4,
        "trigger_counts": {"state_change": 7, "boundary": 3},
        "phase_durations_ms": {"inputs_ms": 20.0, "planner_ms": 4.5},
    }
    description = next(item for item in SENSORS if item.key == "planning_duration")

    assert description.device_class == SensorDeviceClass.DURATION
    assert description.native_unit_of_measurement == UnitOfTime.MILLISECONDS
    assert description.entity_category == EntityCategory.DIAGNOSTIC
    assert description.value_fn(coordinator) == 27.25
    attrs = description.attrs_fn(coordinator)
    assert attrs.pop("planning_status")["last_completed_at"] == "2026-06-27T00:05:00+00:00"
    assert attrs == {
        "last_refresh_succeeded": True,
        "last_completed_at": "2026-06-27T00:05:00+00:00",
        "last_trigger": "state_change",
        "refreshes_last_hour": 8,
        "counters": {
            "requested": 12,
            "completed": 10,
            "succeeded": 9,
            "failed": 1,
            "coalesced": 2,
            "fingerprint_skipped": 5,
            "computed": 4,
        },
        "trigger_counts": {"state_change": 7, "boundary": 3},
        "phase_durations_ms": {"inputs_ms": 20.0, "planner_ms": 4.5},
    }

    del coordinator.refresh_metrics
    assert description.value_fn(coordinator) == 27.25


def test_retired_sensor_helpers_remain_safe_for_diagnostics_without_a_plan() -> None:
    """Keep non-entity diagnostic formatters safe while their registry IDs retire."""

    assert sensor_module._asset_current_state(None, ActionAsset.EV) == "Unknown"
    assert sensor_module._asset_next_state(None, ActionAsset.EV) == "Unknown"


def test_consolidated_ownership_covers_enphase_and_disabled_control_reason() -> None:
    assert (
        sensor_module._asset_owned(
            {"ownership": {"enphase_profile_changed_at": "2026-08-08T00:00:00+00:00"}},
            ActionAsset.ENPHASE,
        )
        is True
    )


def test_consolidated_status_entities_show_live_state_and_action_determination() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    climate_action = PlanAction(
        action_id="climate-1",
        plan_id="plan-1",
        execute_not_before=now + timedelta(hours=1),
        execute_not_after=now + timedelta(hours=1, minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={"hvac_mode": "heat", "target_temperature": 21},
        hard_constraints=["occupied_comfort"],
        reason_codes=["precondition_before_peak"],
        expected_cost_delta=0.42,
        confidence=0.9,
    )
    ev_action = replace(
        climate_action,
        action_id="ev-1",
        execute_not_before=now + timedelta(hours=2),
        execute_not_after=now + timedelta(hours=2, minutes=5),
        asset=ActionAsset.EV,
        kind=ActionKind.EV_START,
        desired_state={"charge_kw": 7},
        reason_codes=["ev_soc_below_target"],
    )
    plan = _plan(
        actions=[ev_action, climate_action],
        device_plans={
            "climate": {
                "current_state_label": "Heat (19 C)",
                "next_planned_state_label": "Preconditioning: Heat to 21 C",
            },
            "ev": {"current_state_label": "Connected, not charging"},
        },
    )
    plan.decision_audit = {
        "summary": "Climate preconditioning won the lowest-cost feasible slot.",
        "policy_order": ["cost", "comfort", "ev_readiness"],
        "marginal_budget": {"forecast_surplus_kwh": 2.0},
        "accepted": [
            {
                "action_id": "climate-1",
                "device": "Climate",
                "score": 0.9,
                "reason": "lower pre-peak price",
            }
        ],
    }
    states = {
        "climate.home": SimpleNamespace(
            state="heat",
            attributes={
                "friendly_name": "Home climate",
                "current_temperature": 19,
                "temperature": 19,
                "temperature_unit": "°C",
                "hvac_action": "heating",
            },
        ),
        "switch.ev": SimpleNamespace(state="off", attributes={"friendly_name": "EV charger"}),
        "binary_sensor.ev_charging": SimpleNamespace(state="off", attributes={}),
        "sensor.ev_soc": SimpleNamespace(state="53", attributes={"unit_of_measurement": "%"}),
    }
    coordinator = _coordinator(
        plan,
        options={
            "climate_control_enabled": True,
            "ev_control_enabled": True,
        },
        entry_data={
            "daikin_climate_entity": "climate.home",
            "ev_charger_entity": "switch.ev",
            "ev_charging_entity": "binary_sensor.ev_charging",
            "ev_soc_entity": "sensor.ev_soc",
            "weather_entity": "weather.home",
        },
        hass=SimpleNamespace(states=SimpleNamespace(get=states.get)),
        store_data={
            "ownership": {"hvac_control": {"phase": "precondition"}},
            "forecast_snapshots": [
                {
                    "plan_id": "plan-1",
                    "built_in_load_forecast": {
                        "source": "built_in_recorder_history",
                        "source_entity_id": "sensor.whole_home_power",
                        "status": "ready",
                        "first_expected_kw": 1.0,
                        "first_upper_kw": 1.3,
                        "live_source_status": "model_fallback",
                        "live_source_outage_seconds": 120,
                        "fallback_status": "active",
                        "fallback_reason": "model_covering_outage",
                        "fallback_remaining_seconds": 480,
                        "fallback_summary": "The model is covering a temporary outage.",
                        "outage_grace_minutes": 10,
                        "current_correction_applied": False,
                        "fallback_applied": True,
                    },
                    "action_load_forecasts": [
                        {
                            "action_id": "climate-1",
                            "valid_at": (now + timedelta(hours=1)).isoformat(),
                            "expected_kw": 2.0,
                            "conservative_kw": 2.4,
                        },
                        {
                            "action_id": "ev-1",
                            "valid_at": (now + timedelta(hours=2)).isoformat(),
                            "expected_kw": 1.5,
                            "conservative_kw": 1.9,
                        },
                    ],
                }
            ],
        },
    )
    coordinator.weather_forecast_diagnostics = {
        "fetch_status": "cached_after_error",
        "source_type": "weather_service_hourly_cache",
        "cache_age_seconds": 901,
        "failure_reason": "HomeAssistantError:unavailable",
    }
    current = next(item for item in SENSORS if item.key == "current_state")
    next_actions = next(item for item in SENSORS if item.key == "next_actions")

    assert current.value_fn(coordinator) == "Climate: Heat (19 C) | EV: Not Charging"
    current_attrs = current.attrs_fn(coordinator)
    assert current_attrs["controlled_assets"][0]["planner_owns_control"] is True
    assert current_attrs["controlled_assets"][0]["entities"][0]["details"] == {
        "current_temperature": 19, "temperature": 19, "temperature_unit": "°C", "hvac_action": "heating",
    }
    assert current_attrs["controlled_assets"][1]["entities"][0]["state"] == "off"
    assert current_attrs["weather_forecast"]["fetch_status"] == "cached_after_error"
    assert current_attrs["load_forecast"]["live_source_status"] == "model_fallback"
    assert current_attrs["load_forecast"]["fallback_applied"] is True
    load_description = next(item for item in SENSORS if item.key == "current_load_forecast")
    load_attrs = load_description.attrs_fn(coordinator)
    assert load_attrs["fallback_remaining_seconds"] == 480
    assert load_attrs["fallback_reason"] == "model_covering_outage"
    assert load_attrs["fallback_status"] == "active"
    assert "temporary outage" in load_attrs["fallback_summary"]

    assert next_actions.value_fn(coordinator) == ("Climate: Preconditioning: Heat to 21 C | EV: Start EV charging")
    action_attrs = next_actions.attrs_fn(coordinator)
    assert [action["action_id"] for action in action_attrs["actions"]] == ["climate-1", "ev-1"]
    assert action_attrs["actions"][0]["determination"]["accepted_decision"]["score"] == 0.9
    assert action_attrs["actions"][0]["determination"]["load_forecast"]["expected_kw"] == 2.0
    assert action_attrs["actions"][1]["determination"]["load_forecast"]["expected_kw"] == 1.5
    assert action_attrs["actions"][0]["desired_state"]["Target temperature C"] == 21
    assert action_attrs["policy_order"] == ["cost", "comfort", "ev_readiness"]
    assert action_attrs["weather_forecast"]["cache_age_seconds"] == 901
    assert action_attrs["ai_explanation"] == {
        "configured": False,
        "available": False,
        "availability_reason": "ai_task_entity_not_configured",
        "result": None,
    }
    assert "plan_confidence" not in action_attrs
    assert "confidence" not in action_attrs["actions"][0]


def test_operational_summaries_hide_disabled_controls() -> None:
    now = datetime(2026, 8, 15, tzinfo=UTC)
    actions = [
        PlanAction(
            action_id="climate-1",
            plan_id="plan-1",
            execute_not_before=now,
            execute_not_after=now + timedelta(minutes=5),
            asset=ActionAsset.DAIKIN,
            kind=ActionKind.SET_HVAC,
            desired_state={"hvac_mode": "heat"},
            hard_constraints=[],
            reason_codes=[],
            expected_cost_delta=0.0,
            confidence=1.0,
        ),
        PlanAction(
            action_id="enphase-1",
            plan_id="plan-1",
            execute_not_before=now + timedelta(minutes=5),
            execute_not_after=now + timedelta(minutes=10),
            asset=ActionAsset.ENPHASE,
            kind=ActionKind.SET_PROFILE,
            desired_state={"profile": "self_consumption"},
            hard_constraints=[],
            reason_codes=[],
            expected_cost_delta=0.0,
            confidence=1.0,
        ),
    ]
    coordinator = _coordinator(
        _plan(
            actions=actions,
            device_plans={
                "climate": {
                    "current_state_label": "Heat (19 C)",
                    "next_planned_state_label": "Heat to 21 C",
                },
                "enphase": {
                    "current_state_label": "Self-Consumption",
                    "next_planned_state_label": "AI Optimisation",
                },
            },
        ),
        options={
            "climate_control_enabled": True,
            "enphase_control_enabled": False,
        },
        entry_data={
            "daikin_climate_entity": "climate.home",
            "enphase_profile_entity": "select.enphase_profile",
        },
    )
    current = next(item for item in SENSORS if item.key == "current_state")
    next_actions = next(item for item in SENSORS if item.key == "next_actions")

    assert current.value_fn(coordinator) == "Climate: Heat (19 C)"
    assert [item["asset"] for item in current.attrs_fn(coordinator)["controlled_assets"]] == ["Climate"]
    assert next_actions.value_fn(coordinator) == "Climate: Heat to 21 C"
    next_attrs = next_actions.attrs_fn(coordinator)
    assert next_attrs["action_count"] == 1
    assert [action["action_id"] for action in next_attrs["actions"]] == ["climate-1"]


def test_data_quality_reports_input_issues_good_data_and_missing_coverage() -> None:
    issue_plan = _plan(input_issues=["weather_entity_unavailable"])
    issue_attrs = presentation_module.decision_data_quality_attrs(_coordinator(issue_plan))
    assert issue_attrs["status"] == "Input issue"
    assert issue_attrs["summary"] == "1 input issue is limiting this plan."

    issue_plan.input_issues.append("pv_forecast_entity_stale")
    assert presentation_module.decision_data_quality_attrs(_coordinator(issue_plan))["summary"] == (
        "2 input issues are limiting this plan."
    )

    good_plan = _plan()
    good_plan.confidence = 1.0
    good_attrs = presentation_module.decision_data_quality_attrs(_coordinator(good_plan))
    assert good_attrs["status"] == "Good"
    assert good_attrs["summary"] == "No material input-quality limitation affected this plan."
    assert presentation_module.coverage_summary({}, 24) is None


def test_confidence_helper_edge_cases_are_readable() -> None:
    assert presentation_module.confidence_health_score(InputHealth.DEGRADED) == 0.65
    assert presentation_module.forecast_source_confidence(_coordinator(None)) is None

    plan = _plan()
    plan.confidence = 0.8
    assert presentation_module.forecast_source_confidence(_coordinator(plan)) == 0.8
    assert (
        presentation_module.latest_forecast_snapshot(_coordinator(plan, store_data={"forecast_snapshots": "bad"})) == {}
    )
    assert (
        presentation_module.confidence_sources(
            _coordinator(
                plan,
                store_data={"forecast_snapshots": [{"plan_id": "plan-1", "confidence": {"sources": "bad"}}]},
            )
        )
        == []
    )
    assert (
        presentation_module.forecast_coverage_sources(
            _coordinator(plan, store_data={"forecast_snapshots": [{"plan_id": "plan-1", "forecast_coverage": "bad"}]})
        )
        == []
    )
    assert "stitched" in presentation_module.confidence_source_reason({"source": "forecast_series_stitched"})
    assert (
        presentation_module.confidence_source_reason({"source": "forecast_series_leading_fill"})
        == "Confidence source was not classified."
    )
    assert "shorter" in presentation_module.confidence_source_reason({"source": "forecast_series_partial"})
    assert "fails closed" in presentation_module.confidence_source_reason({"source": "point_value_only"})
    assert presentation_module.confidence_source_reason({"source": "invalid_state"}) == (
        "The entity state could not be converted into usable forecast data."
    )
    assert presentation_module.confidence_source_reason({"source": "other"}) == "Confidence source was not classified."

    assert presentation_module.confidence_improvement_actions(
        0.4,
        1.0,
        0.4,
        [{"input": "Load", "entity_id": "sensor.load", "source": "Invalid State", "confidence": 0.4}],
        {},
    ) == ["Fix Load (sensor.load) so it has a numeric usable state."]
    assert presentation_module.confidence_improvement_actions(
        0.5,
        1.0,
        0.5,
        [{"input": "PV", "entity_id": "sensor.pv", "source": "Forecast Series", "confidence": 0.5}],
        {},
    ) == ["Improve PV (sensor.pv) source confidence or data quality."]
    assert presentation_module.confidence_improvement_actions(
        0.65,
        0.65,
        1.0,
        [],
        {"pv": {"issues": ["pv_forecast_entity_unavailable", "pv_forecast_entity_stale"]}},
    ) == ["Resolve pv input issue(s): pv_forecast_entity_unavailable, pv_forecast_entity_stale."]
    assert presentation_module.confidence_improvement_actions(0.8, 1.0, None, [], {}) == [
        "Use forecast-capable entities with confidence metadata for price, PV, load, and weather inputs."
    ]
    assert presentation_module.confidence_improvement_actions(1.0, 1.0, 1.0, [], {}) == [
        "Confidence is already at 100%; no action is needed."
    ]


def test_sensor_platform_setup_groups_planner_sensors(monkeypatch: object) -> None:
    coordinator = _coordinator(_plan())
    entry = SimpleNamespace(entry_id="test_entry", runtime_data=coordinator, data={})
    added: list[object] = []

    asyncio.run(sensor_module.async_setup_entry(SimpleNamespace(), entry, added.extend))

    assert len(added) == len(SENSORS)


def test_next_actions_entity_attributes_stay_below_recorder_budget() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    huge_text = "decision evidence ⚡ " * 2_000
    actions = [
        PlanAction(
            action_id=f"action-{index}-{huge_text}",
            plan_id="plan-1",
            execute_not_before=now + timedelta(minutes=index * 5),
            execute_not_after=now + timedelta(minutes=(index + 1) * 5),
            asset=ActionAsset.EV,
            kind=ActionKind.EV_START,
            desired_state={"detail": huge_text},
            hard_constraints=[huge_text] * 8,
            reason_codes=[huge_text] * 8,
            expected_cost_delta=0.1,
            confidence=0.9,
        )
        for index in range(12)
    ]
    plan = _plan(actions=actions)
    plan.decision_audit = {
        "summary": huge_text,
        "policy_order": [huge_text] * 12,
        "accepted": [
            {"action_id": action.action_id, **{f"evidence-{field}": huge_text for field in range(20)}}
            for action in actions
        ],
    }
    description = next(item for item in SENSORS if item.key == "next_actions")

    attrs = PlannerSensor(_coordinator(plan, options={"ev_control_enabled": True}), description).extra_state_attributes
    encoded_size = len(json.dumps(attrs, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    assert encoded_size <= RECORDER_STATE_ATTRIBUTES_TARGET_BYTES
    assert attrs["attributes_truncated"] is True
    assert attrs["action_count"] == 12


def test_bounded_presentation_does_not_normalize_discarded_evidence() -> None:
    """Large omitted branches must cost no traversal or serialization work."""
    class DiscardedEvidence:
        def __getattribute__(self, name: str) -> object:
            raise AssertionError(f"Discarded evidence was accessed: {name}")

    discarded = DiscardedEvidence()
    retained = {str(index): index for index in range(16)}
    assert presentation_module.bounded_json({**retained, "discarded": discarded}) == retained
    assert presentation_module.bounded_json([*range(12), discarded]) == [*range(12), {"truncated_count": 1}]
    assert presentation_module.bounded_json({"a": {"b": {"c": {"d": discarded}}}}) == {
        "a": {"b": {"c": {"d": "<truncated>"}}},
    }


def test_bounded_presentation_retains_dataclass_and_datetime_conversion() -> None:
    @dataclass
    class Evidence:
        timestamp: datetime
        values: list[int]

    now = datetime(2026, 10, 31, tzinfo=UTC)
    assert presentation_module.bounded_json(Evidence(now, list(range(13)))) == {
        "timestamp": now.isoformat(), "values": [*range(12), {"truncated_count": 1}],
    }


def test_existing_status_surfaces_expose_builtin_load_evidence() -> None:
    plan = _plan()
    coordinator = _coordinator(
        plan,
        store_data={
            "forecast_snapshots": [
                {
                    "plan_id": plan.plan_id,
                    "built_in_load_forecast": {
                        "source": "built_in_recorder_history",
                        "source_entity_id": "sensor.whole_home_power",
                        "status": "ready",
                        "trained_at": "2026-06-27T00:00:00+00:00",
                        "last_attempt_at": "2026-06-27T00:00:00+00:00",
                        "last_attempt_source_entity_id": "sensor.whole_home_power",
                        "last_training_status": "failed",
                        "last_training_quality_failures": ["forecast_accuracy_below_persistence_gate"],
                        "last_training_validation": {"mae_kw": 2.0},
                        "unusable_since": "2026-06-20T00:00:00+00:00",
                        "first_expected_kw": 1.2,
                        "first_upper_kw": 1.5,
                    },
                }
            ]
        },
    )

    attrs = sensor_module._controlled_state_attrs(coordinator)

    assert attrs["load_forecast"]["status"] == "ready"
    assert attrs["load_forecast"]["first_expected_kw"] == 1.2
    assert attrs["load_forecast"]["last_attempt_at"] == "2026-06-27T00:00:00+00:00"
    assert attrs["load_forecast"]["source_entity_id"] == "sensor.whole_home_power"
    assert attrs["load_forecast"]["last_training_status"] == "failed"
    assert attrs["load_forecast"]["last_training_validation"] == {"mae_kw": 2.0}
    assert presentation_module.action_load_forecast_attrs(coordinator, "missing") == {}
    assert (
        presentation_module.action_load_forecast_attrs(
            _coordinator(plan, store_data={"forecast_snapshots": []}),
            "missing",
        )
        == {}
    )
    assert (
        presentation_module.action_load_forecast_attrs(
            _coordinator(
                plan,
                store_data={"forecast_snapshots": [{"plan_id": plan.plan_id, "action_load_forecasts": []}]},
            ),
            "missing",
        )
        == {}
    )
    assert (
        presentation_module.confidence_source_reason({"source": "built_in_recorder_history"})
        == "A local deterministic forecast learned from measured household load in Home Assistant Recorder."
    )


def test_sensor_helper_edge_cases_for_labels_and_timeline() -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    profile_action = PlanAction(
        action_id="enphase-1",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.ENPHASE,
        kind=ActionKind.SET_PROFILE,
        desired_state={"profile": "Self-Consumption"},
        hard_constraints=[],
        reason_codes=["enphase_price_spread_above_threshold"],
        expected_cost_delta=0.3,
        confidence=0.7,
    )
    restore_action = PlanAction(
        action_id="enphase-restore",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.ENPHASE,
        kind=ActionKind.RESTORE_AI,
        desired_state={"profile": "AI Optimisation"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    climate_action = PlanAction(
        action_id="climate-1",
        plan_id="plan-1",
        execute_not_before=now,
        execute_not_after=now + timedelta(minutes=5),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={"hvac_mode": "off"},
        hard_constraints=[],
        reason_codes=[],
        expected_cost_delta=None,
        confidence=1.0,
    )
    start_action = PlanAction(
        action_id="ev-start",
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

    assert sensor_module._asset_timeline_state({"timeline": []}, "current") == {"state": "unknown"}
    assert sensor_module._asset_timeline_state({"timeline": ["bad", {"state": "charging"}]}, "current") == {
        "state": "unknown"
    }
    assert sensor_module._asset_timeline_state(
        {"timeline": [{"state": "idle"}, "bad", {"state": "idle"}, {"state": "charging", "target_soc_percent": 80}]},
        "next",
    ) == {"state": "charging", "target_soc_percent": 80}
    assert sensor_module._timeline_state_label({"state": "charging", "charge_kw": 7}) == "Charging (7 kW)"
    assert sensor_module._timeline_state_label({"state": "charging", "battery_charge_kw": 3}) == "Charging (3 kW)"
    assert (
        sensor_module._timeline_state_label({"state": "discharging", "battery_discharge_kw": 2}) == "Discharging (2 kW)"
    )
    assert (
        sensor_module._timeline_state_label({"state": "preconditioning", "hvac_mode": "heat"})
        == "Preconditioning: Heat"
    )
    assert presentation_module.plain_action(profile_action)["decision"] == "Switch Enphase profile to Self-Consumption."
    assert "requires_haeo_plan" not in presentation_module.plain_action(profile_action)
    assert presentation_module.action_sentence(restore_action) == "Restore Enphase to AI Optimisation."
    assert presentation_module.action_sentence(climate_action) == "Set climate to Off."
    climate_action.kind = ActionKind.RELEASE_HVAC
    assert (
        presentation_module.action_sentence(climate_action) == "Release climate control to the configured automations."
    )
    assert presentation_module.action_sentence(start_action) == "Start EV charging"
    assert presentation_module.plain_state_details(
        {
            "state": "set_hvac",
            "reason_codes": ["hvac_thermal_shift_before_expensive_period"],
            "execute_not_before": now.isoformat(),
            "bad_time": "not-a-time",
            "ignored": None,
        }
    ) == {
        "State": "Set HVAC",
        "Reasons": [
            "Heating or cooling now because electricity is cheap and the home can coast through a later "
            "expensive period."
        ],
        "Start": "Sat 27 Jun, 00:00",
        "Bad Time": "not-a-time",
    }
    daylight_details = presentation_module.plain_state_details(
        {
            "daylight_lowest_cost": {
                "enabled": True,
                "applicable": True,
                "forecast_complete": False,
                "selected": False,
                "window_start_utc": now.isoformat(),
                "window_end_utc": (now + timedelta(hours=8)).isoformat(),
                "reason": "ev_daylight_forecast_incomplete",
                "unavailable_detail": None,
            },
            "allocation_source_now": "ready_by_fallback",
            "allocated_slots": [
                {"allocation_source": "daylight"},
                {"allocation_source": "ready_by_fallback"},
            ],
        }
    )
    assert daylight_details["Daylight lowest-cost charging"] == {
        "Enabled": True,
        "Applicable": True,
        "Forecast Complete": False,
        "Selected": False,
        "Sunrise": "Sat 27 Jun, 00:00",
        "Sunset": "Sat 27 Jun, 08:00",
        "Status": (
            "The complete remaining sunrise-to-sunset forecast is not available, so ready-by scheduling is used."
        ),
    }
    assert daylight_details["Current allocation source"] == "Ready-by fallback"
    assert daylight_details["Charging allocation sources"] == [
        "Daylight preference",
        "Ready-by fallback",
    ]
    assert (
        presentation_module.reason_summary("away_hvac_policy") == "Nobody is home, so climate control can be reduced."
    )
    assert presentation_module.reason_summary(123) == ""
    assert sensor_module._charge_state_label_from_raw("unknown") is None
    assert (
        sensor_module._charge_timeline_state_label({"state": "charging", "target_soc_percent": 80}) == "Charging to 80%"
    )
    assert sensor_module._charge_timeline_state_label({"state": "idle"}) == "Not Charging"
    assert presentation_module.display_state("") == "Unknown"
    assert presentation_module.display_state("ev_soc_ai_hvac") == "EV SOC AI HVAC"
    assert presentation_module.bounded_json({"a": {"b": {"c": {"d": {"e": 1}}}}}) == {
        "a": {"b": {"c": {"d": "<truncated>"}}}
    }
    assert presentation_module.bounded_json(list(range(13)))[-1] == {"truncated_count": 1}


def test_planned_action_windows_show_explicit_home_assistant_local_date(monkeypatch: object) -> None:
    monkeypatch.setattr(
        presentation_module.dt_util,
        "as_local",
        lambda value: value.astimezone(ZoneInfo("Australia/Melbourne")),
    )
    start = datetime(2026, 8, 8, 5, 30, tzinfo=UTC)
    action = PlanAction(
        action_id="climate-precondition",
        plan_id="plan-1",
        execute_not_before=start,
        execute_not_after=start + timedelta(minutes=30),
        asset=ActionAsset.DAIKIN,
        kind=ActionKind.SET_HVAC,
        desired_state={"phase": "preconditioning", "hvac_mode": "heat", "target_temperature": 24},
        hard_constraints=[],
        reason_codes=["hvac_thermal_shift_before_expensive_period"],
        expected_cost_delta=0.2,
        confidence=0.7,
    )

    assert presentation_module.action_window(action) == "Sat 8 Aug, 15:30-16:00"
    assert presentation_module.plain_state_details({"execute_not_before": start})["Start"] == "Sat 8 Aug, 15:30"
    action.execute_not_before = datetime(2026, 8, 8, 13, 50, tzinfo=UTC)
    action.execute_not_after = datetime(2026, 8, 8, 14, 10, tzinfo=UTC)
    assert presentation_module.action_window(action) == "Sat 8 Aug, 23:50-Sun 9 Aug, 00:10"
    action.execute_not_before = None
    assert presentation_module.action_window(action) == "Next planning window"
    assert presentation_module.date_time_label("not-a-time") == "not-a-time"
    assert presentation_module.local_datetime(datetime(2026, 8, 8, 15, 30)) == datetime(2026, 8, 8, 15, 30)


def test_sensor_configured_state_and_presence_helpers_cover_fallbacks() -> None:
    assert sensor_module._configured_state_value(_coordinator(_plan()), "missing") is None
    assert (
        sensor_module._configured_state_value(
            _coordinator(_plan(), entry_data={"ev_charging_entity": "sensor.ev"}, hass=_hass_with_states({})),
            "ev_charging_entity",
        )
        is None
    )
    assert (
        sensor_module._configured_state_value(
            _coordinator(
                _plan(),
                entry_data={"ev_charging_entity": "sensor.ev"},
                hass=_hass_with_states({"sensor.ev": "charging"}),
            ),
            "ev_charging_entity",
        )
        == "charging"
    )


def _coordinator(
    plan: EnergyPlan | None,
    *,
    store_data: dict[str, object] | None = None,
    options: dict[str, object] | None = None,
    entry_data: dict[str, object] | None = None,
    hass: object | None = None,
) -> SimpleNamespace:
    stored = dict(store_data or {})
    configured_options = dict(options or {})
    configured_entry_data = dict(entry_data or {})
    production = stored.get("production")
    if isinstance(production, dict) and production.get("dry_run_ready_cycles", 0) >= 3:
        production = dict(production)
        production.setdefault(
            "dry_run_evidence_fingerprint",
            sensor_module.production_evidence_fingerprint(configured_entry_data, configured_options),
        )
        stored["production"] = production
    active_control = (
        configured_options.get("planner_enabled") is True
        and configured_options.get("dry_run") is False
        and isinstance(stored.get("production"), dict)
        and stored["production"].get("armed") is True
    )
    return SimpleNamespace(
        data=plan,
        store=SimpleNamespace(data=stored),
        options=configured_options,
        entry_data=configured_entry_data,
        entry=SimpleNamespace(entry_id="test_entry"),
        hass=hass,
        active_control=active_control,
        effective_control=active_control,
        automatic_control_requested=(
            configured_options.get("planner_enabled") is True and configured_options.get("dry_run") is False
        ),
    )


def _hass_with_states(values: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        states=SimpleNamespace(
            get=lambda entity_id: None if entity_id not in values else SimpleNamespace(state=values[entity_id])
        )
    )


def _plan(
    *,
    actions: list[PlanAction] | None = None,
    preview: list[dict[str, object]] | None = None,
    input_issues: list[str] | None = None,
    device_plans: dict[str, object] | None = None,
) -> EnergyPlan:
    return EnergyPlan(
        plan_id="plan-1",
        created_at=datetime(2026, 6, 27, tzinfo=UTC),
        horizon_hours=24,
        interval_minutes=5,
        status="current",
        health=InputHealth.HEALTHY,
        mode=PlannerMode.ACTIVE_HEALTHY,
        summary="test summary",
        confidence=0.875,
        estimated_daily_cost=3.25,
        actions=actions or [],
        preview=preview or [],
        input_issues=input_issues or [],
        device_plans=device_plans or {},
    )


@pytest.mark.parametrize(("selected", "source", "live", "time_offset", "authority"), [
    ("ai", "ai", True, 1, "valid"),
    ("ai", "ai", False, -1, "expired"),
    ("ai", "ai", False, 1, "unavailable"),
    ("deterministic", "ai", False, 1, "source_changed"),
    ("ai", "deterministic", True, 1, "source_changed"),
])
def test_next_actions_reports_selected_source_and_live_ai_authority(
    monkeypatch, selected, source, live, time_offset, authority,
) -> None:
    plan = _plan()
    plan.decision_audit.update(
        source=source, ai_status="ai_accepted", ai_refresh_pending=True,
        ai_valid_until=(plan.created_at + timedelta(minutes=time_offset)).isoformat(),
    )
    monkeypatch.setattr(presentation_module.dt_util, "utcnow", lambda: plan.created_at)
    coordinator = _coordinator(plan, options={"decision_source": selected})
    coordinator._ai_plan_current = lambda candidate: candidate is plan and live

    attrs = sensor_module._next_actions_attrs(coordinator)

    assert attrs["decision_source"] == source
    assert attrs["selected_decision_source"] == selected
    assert attrs["ai_schedule_authority"] == authority
    if source == "ai":
        assert attrs["ai_schedule_status"] == "ai_accepted"
        assert attrs["ai_schedule_refresh_pending"] is True


def test_next_actions_ai_explanation_exposes_latest_accepted_response() -> None:
    coordinator = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.extended_openai_ai_task", "pv_forecast_entity": "sensor.pv"},
        store_data={
            "ai_recommendations": [
                {
                    "created_at": "2026-06-27T00:00:00+00:00",
                    "plan_id": "plan-1",
                    "plan_fingerprint": _material_plan_fingerprint(_plan()),
                    "status": "accepted",
                    "service_called": "ai_task.generate_data",
                    "ai_task_entity": "ai_task.extended_openai_ai_task",
                    "rejected_reason": None,
                    "accepted": {
                        "outcome": "action_required",
                        "summary": "The PV input needs attention.",
                        "affected_item": "pv_forecast_entity",
                        "problem": "Only a current point is available.",
                        "next_step": "Map a timestamped PV forecast.",
                        "expected_benefit": "Solar-aware planning can use the full horizon.",
                        "verification": "Check forecast coverage in Next actions.",
                    },
                }
            ]
        },
    )

    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs["available"] is True
    assert attrs["ai_task_entity"] == "ai_task.extended_openai_ai_task"
    assert attrs["outcome"] == "action_required"
    assert attrs["summary"] == "The PV input needs attention."
    assert attrs["recommended_action"] == {
        "affected_item": {
            "key": "pv_forecast_entity",
            "name": "PV forecast input",
            "configured_value": "sensor.pv",
        },
        "problem": "Only a current point is available.",
        "next_step": "Map a timestamped PV forecast.",
        "expected_benefit": "Solar-aware planning can use the full horizon.",
        "verification": "Check forecast coverage in Next actions.",
    }


def test_next_actions_ai_explanation_uses_effective_entity_and_service_availability() -> None:
    states = {"ai_task.provider": SimpleNamespace(state="ready")}
    services_available = False
    hass = SimpleNamespace(
        states=SimpleNamespace(get=states.get),
        services=SimpleNamespace(
            has_service=lambda domain, service: services_available
            and (domain, service) == ("ai_task", "generate_data")
        ),
    )
    coordinator = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.provider"},
        hass=hass,
    )

    assert sensor_module._ai_advice_attrs(coordinator)["availability_reason"] == "ai_service_unavailable"

    services_available = True
    assert sensor_module._ai_advice_attrs(coordinator)["available"] is True

    states.clear()
    assert sensor_module._ai_advice_attrs(coordinator)["availability_reason"] == "ai_task_entity_unavailable"


@pytest.mark.parametrize("same_plan", [False, True])
def test_next_actions_ai_explanation_only_reuses_response_from_the_current_provider(same_plan: bool) -> None:
    previous = _plan()
    current = previous if same_plan else replace(previous, plan_id="plan-2")
    coordinator = _coordinator(
        current,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "created_at": "2026-06-27T00:00:00+00:00",
                    "plan_id": previous.plan_id,
                    "plan_fingerprint": _material_plan_fingerprint(previous),
                    "ai_task_entity": "ai_task.provider",
                    "status": "accepted",
                    "accepted": {"outcome": "no_action_needed", "summary": "Still applicable."},
                }
            ]
        },
    )

    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs["plan_id"] == "plan-1"
    assert "current_plan_id" not in attrs
    assert attrs.get("reused_for_current_plan", False) is not same_plan
    assert attrs["summary"] == "Still applicable."

    coordinator.entry_data["ai_task_entity"] = "ai_task.replacement"
    assert "summary" not in sensor_module._ai_advice_attrs(coordinator)


def test_next_actions_ai_explanation_keeps_rejection_visible_for_equivalent_new_plan() -> None:
    previous = _plan()
    current = replace(previous, plan_id="plan-2")
    coordinator = _coordinator(
        current,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "plan_id": previous.plan_id,
                    "plan_fingerprint": _material_plan_fingerprint(previous),
                    "status": "rejected",
                    "accepted": {},
                    "rejected_reason": "ai_response_not_actionable",
                    "rejected_detail": {
                        "reason": "ai_response_not_actionable",
                        "message": "The provider did not return a complete actionable result.",
                    },
                }
            ]
        },
    )

    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs["reused_for_current_plan"] is True
    assert attrs["rejected_reason"] == "ai_response_not_actionable"


def test_next_actions_ai_explanation_reuses_latest_legacy_nested_fingerprint() -> None:
    previous = _plan()
    current = replace(previous, plan_id="plan-2")
    coordinator = _coordinator(
        current,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "plan_id": previous.plan_id,
                    "status": "accepted",
                    "rejected_detail": {"plan_fingerprint": _material_plan_fingerprint(previous)},
                    "accepted": {"outcome": "no_action_needed", "summary": "Legacy result remains applicable."},
                }
            ]
        },
    )

    assert sensor_module._ai_advice_attrs(coordinator)["summary"] == "Legacy result remains applicable."


def test_next_actions_ai_explanation_hides_cached_and_pending_results_without_provider() -> None:
    previous = _plan()
    current = replace(previous, plan_id="plan-2")
    fingerprint = _material_plan_fingerprint(current)
    coordinator = _coordinator(
        current,
        store_data={
            "ai_recommendations": [
                {
                    "plan_id": previous.plan_id,
                    "plan_fingerprint": fingerprint,
                    "status": "accepted",
                    "accepted": {"outcome": "no_action_needed", "summary": "Should be hidden."},
                }
            ]
        },
    )
    coordinator._ai_advice_pending_fingerprint = fingerprint
    coordinator._ai_advice_pending_reason = "ai_rate_limited"

    assert sensor_module._ai_advice_attrs(coordinator) == {
        "configured": False,
        "available": False,
        "availability_reason": "ai_task_entity_not_configured",
        "result": None,
    }


def test_next_actions_ai_explanation_does_not_reuse_older_matching_response() -> None:
    older = _plan()
    latest = _plan(preview=[{"import_price": 0.4}])
    current = replace(older, plan_id="plan-3")
    current_fingerprint = _material_plan_fingerprint(current)
    coordinator = _coordinator(
        current,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "plan_id": older.plan_id,
                    "plan_fingerprint": _material_plan_fingerprint(older),
                    "status": "accepted",
                    "accepted": {"outcome": "no_action_needed", "summary": "Old A result."},
                },
                {
                    "plan_id": latest.plan_id,
                    "plan_fingerprint": _material_plan_fingerprint(latest),
                    "status": "accepted",
                    "accepted": {"outcome": "no_action_needed", "summary": "Latest B result."},
                },
            ]
        },
    )
    coordinator._ai_advice_pending_fingerprint = current_fingerprint
    coordinator._ai_advice_pending_reason = "request_in_flight"

    assert sensor_module._ai_advice_attrs(coordinator)["result"] is None


def test_next_actions_ai_explanation_reports_pending_for_current_plan() -> None:
    plan = _plan()
    coordinator = _coordinator(plan, entry_data={"ai_task_entity": "ai_task.provider"})
    coordinator._ai_advice_pending_fingerprint = _material_plan_fingerprint(plan)
    coordinator._ai_advice_pending_reason = "ai_rate_limited"

    assert sensor_module._ai_advice_attrs(coordinator) == {
        "configured": True,
        "available": True,
        "availability_reason": None,
        "result": None,
        "pending_reason": "ai_rate_limited",
    }

    coordinator._ai_advice_pending_fingerprint = "stale"


def test_next_actions_ai_explanation_handles_enabled_without_response_and_non_dict_payloads() -> None:
    no_response = _coordinator(_plan(), entry_data={"ai_task_entity": "ai_task.provider"})
    assert sensor_module._ai_advice_attrs(no_response)["result"] is None


    coordinator = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "plan_id": "plan-1",
                    "plan_fingerprint": _material_plan_fingerprint(_plan()),
                    "status": None,
                    "accepted": "invalid",
                    "rejected_detail": "invalid",
                    "rejected_reason": None,
                }
            ]
        },
    )
    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs["outcome"] is None
    assert attrs["rejected_detail"] == {}

    malformed = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={"ai_recommendations": ["bad"]},
    )
    malformed.store.data["ai_recommendations"] = "bad"
    assert sensor_module._ai_advice_attrs(malformed)["result"] is None


def test_next_actions_ai_explanation_exposes_rejection_detail() -> None:
    coordinator = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.extended_openai_ai_task"},
        store_data={
            "ai_recommendations": [
                {
                    "created_at": "2026-06-27T00:00:00+00:00",
                    "plan_id": "plan-1",
                    "plan_fingerprint": _material_plan_fingerprint(_plan()),
                    "status": "rejected",
                    "service_called": "ai_task.generate_data",
                    "ai_task_entity": "ai_task.extended_openai_ai_task",
                    "rejected_reason": "ai_response_forbidden_fields",
                    "rejected_detail": {
                        "reason": "ai_response_forbidden_fields",
                        "message": "The AI response included forbidden fields.",
                        "fields": ["hard_constraint_changes"],
                    },
                    "accepted": {},
                }
            ]
        },
    )

    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs["service_called"] == "ai_task.generate_data"
    assert attrs["ai_task_entity"] == "ai_task.extended_openai_ai_task"
    assert attrs["rejected_reason"] == "ai_response_forbidden_fields"
    assert attrs["rejected_detail"]["message"] == "The AI response included forbidden fields."
    assert attrs["rejected_detail"]["fields"] == ["hard_constraint_changes"]


def test_next_actions_ai_explanation_hides_legacy_history_without_plan_fingerprint() -> None:
    coordinator = _coordinator(
        _plan(),
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={
            "ai_recommendations": [
                {
                    "status": "rejected",
                    "service_called": "ai_task.generate_data",
                    "rejected_reason": "ai_response_not_json",
                    "accepted": {},
                }
            ]
        },
    )

    attrs = sensor_module._ai_advice_attrs(coordinator)

    assert attrs == {
        "configured": True,
        "available": True,
        "availability_reason": None,
        "result": None,
    }


def test_next_actions_ai_explanation_hides_stale_or_unsafe_plan_advice() -> None:
    plan = _plan()
    recommendation = {
        "plan_id": plan.plan_id,
        "plan_fingerprint": _material_plan_fingerprint(plan),
        "status": "accepted",
        "accepted": {"outcome": "no_action_needed", "summary": "stale"},
    }
    changed = _plan(preview=[{"import_price": 0.4}])
    changed_coordinator = _coordinator(
        changed,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={"ai_recommendations": [recommendation]},
    )
    assert sensor_module._ai_advice_attrs(changed_coordinator)["result"] is None
    unsafe = _plan()
    unsafe.health = InputHealth.UNSAFE
    unsafe.status = "unsafe"
    unsafe_coordinator = _coordinator(
        unsafe,
        entry_data={"ai_task_entity": "ai_task.provider"},
        store_data={"ai_recommendations": [recommendation]},
    )

    assert sensor_module._ai_advice_attrs(unsafe_coordinator)["result"] is None


def test_data_quality_explains_the_limiting_source_without_percentages() -> None:
    plan = _plan()
    plan.confidence = 0.7
    coordinator = _coordinator(
        plan,
        store_data={
            "forecast_snapshots": [
                {
                    "plan_id": "plan-1",
                    "confidence": {
                        "overall": 0.7,
                        "forecast_source_confidence": 0.7,
                        "sources": [
                            {
                                "config_key": "pv_forecast_entity",
                                "entity_id": "sensor.pv",
                                "source": "point_value_repeated",
                                "confidence": 0.7,
                            },
                            {
                                "config_key": "amber_import_price_entity",
                                "entity_id": "sensor.import",
                                "source": "forecast_series",
                                "confidence": 1.0,
                            },
                        ],
                    },
                    "forecast_coverage": [
                        {
                            "config_key": "pv_forecast_entity",
                            "entity_id": "sensor.pv",
                            "classification": "healthy",
                            "first_timestamp": "2026-07-12T00:00:00+00:00",
                            "last_timestamp": "2026-07-12T11:55:00+00:00",
                            "covered_hours": 12.0,
                            "continuous_hours": 12.0,
                            "longest_continuous_hours": 12.0,
                            "leading_missing_slots": 0,
                            "trailing_missing_slots": 144,
                            "internal_missing_slots": 0,
                            "leading_gap_filled_slots": 0,
                            "leading_gap_filled_hours": 0.0,
                            "ignored_extra": "bounded",
                        },
                        "bad",
                    ],
                }
            ]
        },
    )

    attrs = sensor_module._next_actions_attrs(coordinator)["data_quality"]

    assert attrs["status"] == "Fallback data"
    assert attrs["summary"] == "PV forecast uses the weakest data source in this plan."
    assert attrs["limiting_inputs"] == [
        {
            "input": "PV forecast",
            "entity_id": "sensor.pv",
            "source": "Point Value Repeated",
            "reason": "Only a current point value was found, so it is repeated across the planning horizon with "
            "a conservative fallback weight.",
            "coverage": "12 of 24 planning hours available",
        }
    ]
    assert "overall_confidence" not in attrs
    assert "calculation" not in attrs
    assert "source_confidence" not in attrs
    assert attrs["improvement_actions"] == [
        "Replace PV forecast (sensor.pv) with an entity that exposes forecast data for the planning horizon, "
        "or add source confidence metadata."
    ]
    assert attrs["input_issues"] == []


def test_live_state_entities_preserve_charge_and_timeline_fallbacks() -> None:
    plan = _plan(device_plans={"ev": {"timeline": [{"state": "charging", "charge_kw": 7.2}]}})
    coordinator = _coordinator(plan, options={"ev_control_enabled": True})
    entity = PlannerSensor(coordinator, next(item for item in SENSORS if item.key == "mode"))
    assert entity.native_value == "review"
    assert sensor_module._asset_current_state(plan, ActionAsset.EV) == "Charging (7.2 kW)"
    assert sensor_module._asset_next_state(plan, ActionAsset.EV) == "Idle"
    assert sensor_module._ev_current_charge_state(coordinator) == "Charging (7.2 kW)"
    assert sensor_module._ev_current_charge_state(_coordinator(None)) == "Unknown"
    assert sensor_module._charge_timeline_state_label({"state": "charging"}) == "Charging"
    assert sensor_module._charge_timeline_state_label({"state": "unavailable"}) == "Unavailable"
    assert sensor_module._timeline_state_label({"state": "charging", "target_soc_percent": 85}) == "Charging to 85%"
    assert sensor_module._timeline_state_label({"state": "idle", "profile": "Self-Consumption"}) == (
        "Idle: Self-Consumption"
    )
    for raw, expected in [("on", "Charging"), ("fully_charged", "Fully Charged"), ("paused", "Paused")]:
        assert sensor_module._charge_state_label_from_raw(raw) == expected
    malformed = _coordinator(plan, entry_data={"ai_task_entity": "ai_task.provider"},
                             store_data={"ai_recommendations": ["invalid"]})
    assert sensor_module._next_actions_attrs(malformed)["ai_explanation"]["result"] is None


def test_shared_data_quality_handles_unsafe_and_missing_plan() -> None:
    assert presentation_module.decision_data_quality_attrs(_coordinator(None)) == {}
    plan = _plan()
    plan.health = InputHealth.UNSAFE
    plan.confidence = 0
    attrs = sensor_module._next_actions_attrs(_coordinator(plan))["data_quality"]
    assert attrs["status"] == "Unsafe inputs"
    assert presentation_module.display_state("   ") == "Unknown"


def test_plan_health_exposes_pending_restore_until_durable_ownership_clears() -> None:
    coordinator = _coordinator(_plan(), store_data={"ownership": {"hvac_control": {
        "required_evidence_lost": "hvac_release_failed",
        "zone_states": {"climate.zone": {"target_temperature": 20}},
    }}})
    health = next(item for item in SENSORS if item.key == "plan_health")
    assert health.value_fn(coordinator) == "degraded"
    attrs = health.attrs_fn(coordinator)
    assert attrs["input_health"] == "healthy"
    assert attrs["pending_hvac_restore"]["zone_targets"] == {"climate.zone": {"target_temperature": 20}}
    assert attrs["issues"][-1]["code"] == "hvac_release_failed"
    coordinator.data.health = InputHealth.UNSAFE
    assert health.value_fn(coordinator) == "unsafe"
    coordinator.data.health = InputHealth.HEALTHY
    coordinator.store.data["ownership"] = {}
    assert health.value_fn(coordinator) == "healthy"
    assert health.attrs_fn(coordinator)["pending_hvac_restore"] == {}


def test_plan_health_handles_legacy_non_mapping_hvac_ownership() -> None:
    from custom_components.ha_energy_planner.storage import _normalize_loaded_data

    health = next(item for item in SENSORS if item.key == "plan_health")
    for legacy_control in (None, [], "legacy"):
        stored = _normalize_loaded_data({"ownership": {"hvac_control": legacy_control}})
        coordinator = _coordinator(_plan(), store_data=stored)
        assert health.value_fn(coordinator) == "healthy"
        assert health.attrs_fn(coordinator)["pending_hvac_restore"] == {}
        assert sensor_module._decision_summary_attrs(coordinator)["climate"]["pending_restore"] == {}


def test_decision_summary_preserves_climate_blockers_and_restore_targets() -> None:
    coordinator = _coordinator(_plan(), store_data={
        "climate_engine": {"modes": {"heat": {"blockers": ["history_days", "validation_windows"]}}},
        "ownership": {"hvac_control": {
            "required_evidence_lost": "hvac_release_failed",
            "zone_states": {"climate.zone": {"target_temperature": 20}},
        }},
    })
    climate = sensor_module._decision_summary_attrs(coordinator)["climate"]
    assert climate["readiness"]["heat"]["blockers"] == ["history_days", "validation_windows"]
    assert climate["pending_restore"]["zone_states"]["climate.zone"]["target_temperature"] == 20


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("start_reason", ["ev_start_clear_saving", "ev_wait_misses_readiness_buffer"])
def test_decision_summary_keeps_issued_ev_start_after_replan(legacy: bool, start_reason: str) -> None:
    now = datetime(2026, 6, 27, tzinfo=UTC)
    comparison = {
        "decision": "start_now", "reason": start_reason,
        "start_now": {"start": now.isoformat(), "estimated_cost": 0.1},
        "wait": {"start": (now + timedelta(minutes=30)).isoformat(), "estimated_cost": 0.2},
    }
    action = PlanAction(
        "ev", "plan-1", now, now + timedelta(minutes=5), ActionAsset.EV, ActionKind.EV_SCHEDULE,
        {"charging_required_now": True, "start_comparison": comparison}, [], [], None, 1.0,
    )
    dispatched_at = now + timedelta(seconds=1)
    issued = {
        "asset": "ev", "attempted_at": now.isoformat(), "result": "applied", "reason": "ev_charging_confirmed",
        "command_sent": True, "desired_state": action.desired_state,
    }
    cap_only = {**issued, "result": "failed", "reason": "ev_power_limit_unconfirmed"}
    if not legacy:
        issued["ev_start_dispatched_at"] = dispatched_at.isoformat()
    coordinator = _coordinator(_plan(actions=[action]), store_data={"execution_audit": [
        issued, cap_only, {**issued, "command_sent": False}, {**issued, "desired_state": None},
        {**issued, "desired_state": {"charging_required_now": False}}, {"asset": "enphase_export_limit"},
    ]})
    attrs = sensor_module._decision_summary_attrs(coordinator)
    assert attrs["ev_start_comparison"] == comparison
    coordinator.data = _plan()
    replanned = sensor_module._decision_summary_attrs(coordinator)
    assert replanned["ev_start_comparison"] == {}
    assert replanned["ev_last_start_dispatch"] == {
        "dispatched_at": (now if legacy else dispatched_at).isoformat(),
        "result": "applied", "reason": "ev_charging_confirmed", "comparison": comparison,
    }


def test_clock_dependent_status_exposes_stalled_planning_without_new_plan(monkeypatch):
    plan = _plan()
    coordinator = _coordinator(plan, entry_data={"daikin_climate_entity": "climate.main"},
                               options={"climate_control_enabled": True})
    coordinator.last_refresh_metadata = {"succeeded": True, "completed_at": plan.created_at}
    maximum = timedelta(minutes=max(plan.interval_minutes * 2, 15))
    monkeypatch.setattr(sensor_module.dt_util, "utcnow", lambda: plan.created_at + maximum)
    assert sensor_module._plan_health_state(coordinator) == "healthy"
    assert not presentation_module.planning_status(coordinator)["stalled"]
    monkeypatch.setattr(sensor_module.dt_util, "utcnow", lambda: plan.created_at + maximum + timedelta(seconds=1))
    assert sensor_module._plan_health_state(coordinator) == "degraded"
    assert sensor_module._plan_health_attrs(coordinator)["plan_status"] == "stale"
    assert "planning_refresh_stale" in [x["code"] for x in sensor_module._plan_health_attrs(coordinator)["issues"]]
    assert sensor_module._controlled_state_summary(coordinator).startswith("Planning stale")
    assert sensor_module._controlled_state_attrs(coordinator)["planning_status"]["stalled"]
    assert sensor_module._next_actions_state(coordinator).startswith("Planning stale")
    assert sensor_module._next_actions_attrs(coordinator)["planning_status"]["stalled"]
    assert sensor_module._planning_duration_attrs(coordinator)["planning_status"]["stalled"]
    # Failed refreshes also cannot advertise healthy automatic control.
    monkeypatch.setattr(sensor_module.dt_util, "utcnow", lambda: plan.created_at)
    coordinator.last_refresh_metadata["succeeded"] = False
    assert presentation_module.planning_status(coordinator)["stalled"]


def test_export_execution_blocker_is_visible_in_state_actions_and_health():
    plan = _plan()
    plan.device_plans["enphase_export_limit"] = {
        "ready": True, "current_state_label": "Disabled", "next_planned_state_label": "Enabled — 0 W",
    }
    coordinator = _coordinator(plan, entry_data={"enphase_export_limit_entity": "select.export"},
        options={"enphase_export_limit_control_enabled": True},
        store_data={"ownership": {"enphase_export_limit": {"pause": "export_limit_unconfirmed"}}})
    assert sensor_module._plan_health_state(coordinator) == "degraded"
    assert "control blocked" in sensor_module._controlled_state_summary(coordinator)
    assert "Blocked:" in sensor_module._next_actions_state(coordinator)
    assert "Enabled — 0 W" not in sensor_module._next_actions_state(coordinator)
    assert sensor_module._controlled_state_attrs(coordinator)["export_limit"]["reason"] == "export_limit_unconfirmed"
    assert sensor_module._next_actions_attrs(coordinator)["export_limit"]["ready"] is False
    attrs = sensor_module._plan_health_attrs(coordinator)
    assert attrs["issue_count"] == 1
    assert attrs["issues"][0]["code"] == "export_limit_unconfirmed"
    coordinator.store.data["ownership"]["enphase_export_limit"] = {"pending": {"watts": 0}}
    assert presentation_module.export_limit_status(coordinator)["reason"] == "export_limit_pending"
    coordinator.store.data["ownership"]["enphase_export_limit"] = {"restoring": True}
    assert presentation_module.export_limit_status(coordinator)["reason"] == "export_limit_restoration_pending"


def test_export_pending_request_shows_requested_and_confirmed_settings(monkeypatch):
    plan = _plan()
    now = plan.created_at + timedelta(seconds=600)
    monkeypatch.setattr(presentation_module.dt_util, "utcnow", lambda: now)
    identity = {"entity_id": "sensor.export", "unique_id": "test_export_limit"}
    ownership = {"pause": "export_limit_unconfirmed", "gateway_identity": "a" * 64, "identity": identity, "pending": {
        "watts": None, "submitted_at": plan.created_at.timestamp(), "pre_state": {"watts": 0},
    }}
    observed = {"watts": 500, "gateway_identity": "b" * 64, "identity": identity, "last_readback": now.timestamp()}
    monkeypatch.setattr(presentation_module, "feedback", lambda *_: (observed, None))
    coordinator = _coordinator(plan, hass=_hass_with_states({"sensor.export": "pending"}),
                               store_data={"ownership": {"enphase_export_limit": ownership}})
    assert presentation_module.export_limit_status(coordinator)["pending_request"] == {
        "requested_watts": None, "last_confirmed_watts": 0,
        "requested_at": plan.created_at.isoformat(), "elapsed_seconds": 600,
    }
    observed["gateway_identity"] = ownership["gateway_identity"]
    assert presentation_module.export_limit_status(coordinator)["pending_request"]["last_confirmed_watts"] == 500
    observed.pop("watts")
    assert presentation_module.export_limit_status(coordinator)["pending_request"]["last_confirmed_watts"] == 0
    ownership["pending"].pop("submitted_at")
    assert presentation_module.export_limit_status(coordinator)["pending_request"] == {
        "requested_watts": None, "last_confirmed_watts": 0,
    }
    ownership["pending"].pop("pre_state")
    assert "last_confirmed_watts" not in presentation_module.export_limit_status(coordinator)["pending_request"]
    ownership["pending"]["last_confirmed"] = {"watts": None, "last_readback": now.timestamp()}
    observed.update(watts=500, last_readback=now.timestamp() - 1)
    assert presentation_module.export_limit_status(coordinator)["pending_request"]["last_confirmed_watts"] is None
    observed.clear()
    assert presentation_module.export_limit_status(coordinator)["pending_request"]["last_confirmed_watts"] is None
    ownership["pending"].pop("watts")
    assert "pending_request" not in presentation_module.export_limit_status(coordinator)


def test_export_sensors_show_settled_confirmation_while_waiting_for_new_plan(monkeypatch):
    from custom_components.ha_energy_planner.export_limit_cooldown import control_key

    plan = _plan()
    plan.device_plans["enphase_export_limit"] = {
        "ready": False, "reason": "export_limit_unconfirmed", "current_state_label": "Unconfirmed",
    }
    identity = {"entity_id": "sensor.export", "unique_id": "test_export_limit"}
    observed = {"watts": None, "slew_rate": 100, "pending": False, "identity": identity, "gateway_identity": "a" * 64}
    now = plan.created_at + timedelta(minutes=12)
    monkeypatch.setattr(presentation_module.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(presentation_module, "target_identity", lambda *_: identity)
    monkeypatch.setattr(presentation_module, "feedback", lambda *_: (observed, None))
    coordinator = _coordinator(plan, hass=_hass_with_states({"sensor.export": "disabled"}),
        entry_data={"enphase_export_limit_entity": "sensor.export"},
        options={"enphase_export_limit_control_enabled": True},
        store_data={"ownership": {"enphase_export_limit": {
            "expected": {"watts": None, "slew_rate": 100}, "identity": identity, "gateway_identity": "a" * 64,
        }}, "command_rate_limits": {control_key(identity): {
            "version": 1, "attempted_at": plan.created_at.timestamp(), "checked_at": now.timestamp(),
            "confirmation_request": plan.created_at.timestamp(), "confirmed_at": now.timestamp(),
            "interval_seconds": 300,
        }}})
    assert "Disabled" in sensor_module._controlled_state_summary(coordinator)
    assert "Unconfirmed" not in sensor_module._controlled_state_summary(coordinator)
    assert "Change Rate Limited" in sensor_module._next_actions_state(coordinator)
    assert sensor_module._plan_health_attrs(coordinator)["issues"][0]["code"] == "export_limit_change_rate_limited"
    now += timedelta(minutes=5)
    assert presentation_module.export_limit_status(coordinator)["reason"] == "export_reconciliation_pending"



def test_explicit_export_pause_is_visible_and_unrelated_pause_does_not_block_export():
    coordinator = _coordinator(_plan(), options={"enphase_export_limit_control_enabled": True},
        store_data={"control_pause": {"active": True, "assets": ["enphase_export_limit"]},
                    "ownership": {"enphase_export_limit": "malformed"}})
    assert presentation_module.export_limit_status(coordinator)["reason"] == "enphase_export_limit_control_paused"
    coordinator.store.data["control_pause"]["assets"] = ["daikin"]
    assert not presentation_module.export_limit_status(coordinator)


def test_plan_health_exposes_incompatible_zone_operator_recovery_blocker():
    coordinator = _coordinator(_plan(), store_data={"ownership": {"hvac_control": {
        "required_evidence_lost": "hvac_release_failed",
        "main_state": {"hvac_mode": "off",
                       "zone_recovery_blocker": "saved_zone_targets_incompatible_with_off_baseline"},
        "zone_states": {"climate.zone": {"target_temperature": 24}},
    }}})
    health = next(item for item in SENSORS if item.key == "plan_health")
    attrs = health.attrs_fn(coordinator)
    assert health.value_fn(coordinator) == "degraded" and attrs["input_health"] == "healthy"
    assert attrs["pending_hvac_restore"]["recovery_blocker"] == "saved_zone_targets_incompatible_with_off_baseline"
    assert attrs["pending_hvac_restore"]["zone_targets"] == {"climate.zone": {"target_temperature": 24}}


@pytest.mark.parametrize("main_snapshot", [None, [], "legacy", 0])
def test_pending_restore_health_preserves_legacy_non_mapping_main_snapshots(main_snapshot):
    from custom_components.ha_energy_planner.storage import _normalize_loaded_data

    stored = _normalize_loaded_data({"ownership": {"hvac_control": {
        "required_evidence_lost": "hvac_release_failed",
        "main_state": main_snapshot,
        "zone_states": {"climate.zone": {"target_temperature": 24}},
    }}})
    coordinator = _coordinator(_plan(), store_data=stored)
    health = next(item for item in SENSORS if item.key == "plan_health")
    attrs = health.attrs_fn(coordinator)
    assert health.value_fn(coordinator) == "degraded" and attrs["input_health"] == "healthy"
    assert attrs["pending_hvac_restore"]["main_target"] == main_snapshot
    assert attrs["pending_hvac_restore"]["zone_targets"] == {"climate.zone": {"target_temperature": 24}}
    assert "recovery_blocker" not in attrs["pending_hvac_restore"]


def test_recovery_reports_once_for_identical_household_meter_samples(status_hass, attach_status_entity):
    async def run():
        async with status_hass() as hass:
            meter = SimpleNamespace(state="1200", attributes={"unit": "W"}, last_reported=datetime.now(UTC))
            coordinator = _coordinator(None, entry_data={"household_load_entity": "sensor.house"},
                                       hass=SimpleNamespace(states={"sensor.house": meter}))
            coordinator.last_update_success = True
            description = next(item for item in SENSORS if item.key == "recovery")
            entity = sensor_module.RecoverySensor(coordinator, replace(description, translation_key=None))
            attach_status_entity(hass, entity, "sensor")
            meter.last_reported -= timedelta(minutes=2)
            with patch.object(sensor_module, "recovery_details", wraps=sensor_module.recovery_details) as details:
                entity.async_write_ha_state()
                reported = hass.states.get(entity.entity_id).last_reported
                meter.last_reported += timedelta(minutes=1)
                entity._handle_coordinator_update()
                assert hass.states.get(entity.entity_id).last_reported == reported
                coordinator.store.data["load_source_outage"] = {"entity_id": "sensor.house"}
                meter.last_reported -= timedelta(hours=1)
                entity._handle_coordinator_update()
                assert hass.states.get(entity.entity_id).attributes["reason"] == "sample_too_old"
                assert details.call_count == 3

    asyncio.run(run())


@pytest.mark.parametrize("key", ["current_state", "next_actions", "decision_summary", "plan_health"])
def test_equivalent_plans_keep_published_snapshot(key, monkeypatch):
    def make_plan(identifier, minute):
        start = datetime(2026, 6, 27, 1, minute, tzinfo=UTC)
        action = PlanAction(
            action_id=f"{identifier}-ai-ev-{start.isoformat()}", plan_id=identifier,
            execute_not_before=start, execute_not_after=start + timedelta(minutes=5),
            asset=ActionAsset.EV, kind=ActionKind.EV_START, desired_state={},
            hard_constraints=[], reason_codes=[], expected_cost_delta=0.1, confidence=0.9,
        )
        plan = _plan(actions=[action])
        plan.plan_id = identifier
        plan.device_plans["climate"] = {
            "preconditioning": {"evaluated_at": plan.created_at.isoformat(), "reason": "ready"}
        }
        plan.decision_audit["accepted"] = [{"action_id": action.action_id}]
        return plan

    coordinator = _coordinator(
        make_plan("first", 0), options={"ev_control_enabled": True},
        entry_data={"weather_entity": "weather.home", "enphase_export_limit_entity": "number.export"},
    )
    coordinator.weather_forecast_diagnostics = {"cache_age_seconds": 30, "grace_remaining_seconds": 60}
    pending = {"elapsed_seconds": 5, "requested_watts": 500}
    monkeypatch.setattr(sensor_module, "export_limit_status", lambda _: {"pending_request": pending})
    model = {"model_age_hours": 1.0, "status": "ready", "fallback_remaining_seconds": 60}
    row = {"expected_kw": 1.5, "action_id": coordinator.data.actions[0].action_id,
           "valid_at": coordinator.data.created_at.isoformat()}
    snapshot = {"plan_id": coordinator.data.plan_id, "built_in_load_forecast": model, "action_load_forecasts": [row]}
    coordinator.store.data["forecast_snapshots"] = [snapshot]
    description = next(item for item in SENSORS if item.key == key)
    sensor = description.sensor_type(coordinator, description)
    first = sensor._status_attributes()
    coordinator.data = make_plan("second", 0)
    model.update(model_age_hours=1.1, fallback_remaining_seconds=50)
    snapshot["plan_id"] = coordinator.data.plan_id
    coordinator.data.created_at += timedelta(seconds=5)
    preconditioning = coordinator.data.device_plans["climate"]["preconditioning"]
    preconditioning["evaluated_at"] = coordinator.data.created_at.isoformat()
    row["valid_at"] = coordinator.data.created_at.isoformat()
    row["action_id"] = coordinator.data.actions[0].action_id
    pending["elapsed_seconds"] = 6
    coordinator.weather_forecast_diagnostics.update(cache_age_seconds=40, grace_remaining_seconds=50)
    assert sensor._status_attributes() == first
    if key == "next_actions":
        row["valid_at"] = (coordinator.data.created_at + timedelta(minutes=5)).isoformat()
        assert sensor._status_attributes() != first
        row["valid_at"] = coordinator.data.created_at.isoformat()
        row["expected_kw"] = 2
        assert sensor._status_attributes() != first
        row["expected_kw"] = 1.5
    if key == "decision_summary":
        preconditioning["reason"] = "climate_daily_action_cap_reached"
        assert sensor._status_attributes() != first
        preconditioning["reason"] = "ready"
    else:
        pending["requested_watts"] = 600
        assert sensor._status_attributes() != first
        pending["requested_watts"] = 500
    if key in {"current_state", "next_actions"}:
        coordinator.weather_forecast_diagnostics["availability"] = "cached"
        assert sensor._status_attributes() != first
        coordinator.weather_forecast_diagnostics.pop("availability")
    assert sensor.extra_state_attributes["plan_id"] == "second"
    if key in {"next_actions", "decision_summary"}:
        coordinator.data = make_plan("third", 5)
        assert sensor._status_attributes() != first
    elif key == "current_state":
        model["status"] = "degraded"
        assert sensor._status_attributes() != first


def test_forecast_reports_model_changes_independently_of_snapshot_clocks(monkeypatch):
    coordinator = _coordinator(_plan())
    snapshot = {"plan_id": "a", "created_at": coordinator.data.created_at}
    model = {"model_age_hours": 1.0, "first_expected_kw": 1.2, "status": "ready"}
    monkeypatch.setattr(sensor_module, "latest_forecast_snapshot", lambda _: snapshot)
    monkeypatch.setattr(sensor_module, "built_in_load_forecast_attrs", lambda _: model)
    description = next(item for item in SENSORS if item.key == "current_load_forecast")
    sensor = description.sensor_type(coordinator, description)
    first = sensor._status_attributes()
    snapshot.update(plan_id="b", created_at=coordinator.data.created_at + timedelta(seconds=10))
    model.update(model_age_hours=1.1, fallback_remaining_seconds=300)
    assert sensor._status_attributes() == first
    model["status"] = "degraded"
    assert sensor._status_attributes() != first


def test_ev_status_write_uses_one_summary(status_hass, attach_status_entity, monkeypatch):
    async def run():
        async with status_hass() as hass:
            coordinator = _coordinator(None)
            coordinator.last_update_success = True
            description = next(item for item in SENSORS if item.key == "ev_charging_status")
            sensor = description.sensor_type(coordinator, replace(description, translation_key=None))
            attach_status_entity(hass, sensor, "sensor")
            reports = iter([{"summary": "Charge now active"}, {"summary": "Not charging"}])
            monkeypatch.setattr(sensor_module, "_ev_charging_status", lambda _: next(reports))
            for expected in ("Charge now active", "Not charging"):
                sensor._handle_coordinator_update()
                state = hass.states.get(sensor.entity_id)
                assert state.state == state.attributes["summary"] == expected

    asyncio.run(run())


def test_current_state_ignores_refresh_clocks_but_publishes_stalls():
    attrs = {"planning_status": {"stalled": False, "plan_age_seconds": 2}}
    description = next(item for item in SENSORS if item.key == "current_state")
    sensor = description.sensor_type(_coordinator(_plan()), replace(description, attrs_fn=lambda _: attrs))
    first = sensor._status_attributes()
    attrs["planning_status"].update(last_completed_at="later", plan_age_seconds=3)
    assert sensor._status_attributes() == first
    attrs["planning_status"]["stalled"] = True
    assert sensor._status_attributes() != first
