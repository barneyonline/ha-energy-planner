"""Room demand must precede tariff acquisition regardless of device mode or energy opportunity."""

import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_constraints import _action, _plan
from test_hvac_direction import options, passive, replay
from test_zone_control import BED, MAIN

from custom_components.ha_energy_planner.constraints import ConstraintValidator
from custom_components.ha_energy_planner.hvac_direction import equipment_direction, mapped_direction
from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, DecisionSlot, OccupancyState, Override
from custom_components.ha_energy_planner.ownership import OwnershipState
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.planner_hvac import (
    HVACPlanningPolicy,
    _effective_passive_drift_c_per_hour,
    _room_coast_hours,
)

LIVE = json.loads((Path(__file__).parent / "fixtures/climate/demand_oct_26_2026.json").read_text())


def today(mode="heat", *, main=21.52, bed=19.48):
    # Unmapped head feedback is a synthetic placeholder: direction uses the measured rooms.
    c = replay({**LIVE["case"], "head_temperature": 19})
    c.current_hvac_mode = mode
    c.climate_inputs["zones"][MAIN]["temperature"] = main
    c.climate_inputs["zones"][BED]["temperature"] = bed
    return c


@pytest.mark.parametrize("mode", ["heat", "cool", "off"])
@pytest.mark.parametrize("outdoor", [-10, 16, 40])
def test_october_26_mixed_rooms_do_not_justify_whole_unit_preheating(mode, outdoor):
    c = today(mode)
    c.current_outdoor_temperature_c = outdoor
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = outdoor
        slot.pv_forecast_kw = 10
    c.current_battery_soc_percent = 100
    c.climate_inputs.update(irradiance=740.17, humidity=55)
    assert mapped_direction(c, options(), {}, c.slots[16]) is None
    direction = c.climate_legacy_decision["direction"]
    assert direction["reason"] == "conflicting_room_demand"
    assert direction["equipment_mode"] == mode
    assert direction["evaluated_peak_at"] == c.slots[16].valid_at.isoformat()
    assert all(r["projected_peak_temperature"] is None for r in direction["rooms"].values())
    plan = DryRunPlanner(options(planner_enabled=True, dry_run=False, climate_control_enabled=True)).create_plan(c)
    assert not [a for a in plan.actions if a.asset == ActionAsset.DAIKIN and a.kind == ActionKind.SET_HVAC]
    assert plan.device_plans["climate"]["preconditioning"]["reason"] == "conflicting_room_demand"


@pytest.mark.parametrize("mode", ["heat", "cool", "off"])
def test_comfortable_rooms_cannot_acquire_just_because_equipment_is_running(mode):
    c = today(mode, main=22, bed=22)
    assert HVACPlanningPolicy(options(), {})._next_hvac_period(c) is None
    assert c.climate_legacy_decision["reason"] == "room_demand_unproven"


@pytest.mark.parametrize("mode,temperature", [("heat", 20), ("cool", 25)])
def test_actual_demand_can_select_the_opposite_device_mode(mode, temperature):
    c = today("cool" if mode == "heat" else "heat", main=temperature, bed=temperature)
    assert mapped_direction(c, options(), {}, c.slots[16]) == mode


@pytest.mark.parametrize("mode,drift", [("heat", -0.5), ("cool", 0.6)])
def test_qualified_indoor_prediction_can_create_demand_but_device_mode_cannot(mode, drift):
    c = today("cool" if mode == "heat" else "heat", main=22, bed=22)
    assert mapped_direction(c, options(), {}, c.slots[16]) is None
    if mode == "cool":
        c.slots[16].outdoor_temperature_forecast_c = 30
    assert mapped_direction(c, options(), passive(c, drift), c.slots[16]) == mode


@pytest.mark.parametrize("mode", ["heat", "cool"])
def test_new_acquisition_rechecks_direction_while_same_lifecycle_can_continue(mode):
    c = today(mode, main=22, bed=22)
    desired = {
        "hvac_mode": mode,
        "mode": mode,
        "phase": "preconditioning",
        "lifecycle_id": "owned",
        "period_start": c.slots[16].valid_at,
        "target_temperature": 24 if mode == "heat" else 21,
    }
    a = _action(c.created_at, ActionAsset.DAIKIN, ActionKind.SET_HVAC, desired)
    validator = ConstraintValidator(options(planner_enabled=True, dry_run=False))
    reason = "hvac_heating_need_unproven" if mode == "heat" else "hvac_cooling_need_unproven"
    assert reason in validator.validate_action(c, _plan(c.created_at, a), a, now=c.created_at)
    c.hvac_control = deepcopy(desired)
    ownership = OwnershipState(
        planner_takeover_started_at=c.created_at - timedelta(minutes=1), hvac_control_phase="preconditioning"
    )
    assert reason not in validator.validate_action(c, _plan(c.created_at, a), a, now=c.created_at, ownership=ownership)


@pytest.mark.parametrize("mode,outdoor", [("heat", 5), ("cool", 40)])
def test_outdoor_weather_cannot_fabricate_mapped_indoor_coast(mode, outdoor):
    c = today(mode)
    c.current_outdoor_temperature_c = outdoor
    start, boundary = (24, 21) if mode == "heat" else (21, 24)
    assert _room_coast_hours(c, {}, mode, start, boundary) is None
    assert _effective_passive_drift_c_per_hour(c, mode, {"passive_indoor_drift_c_per_hour": -0.5}) is None
    model = passive(c, -0.5 if mode == "heat" else 0.5)
    assert _room_coast_hours(c, model, mode, start, boundary) == 6
    unknown_closed_room = {MAIN: start, BED: None}
    assert _room_coast_hours(c, model, mode, start, boundary, unknown_closed_room) is None
    HVACPlanningPolicy(options(), model)._project_hvac_coast_slots(
        c,
        mode=mode,
        coast_started_at=c.created_at,
        active_until=c.slots[1].valid_at,
        starting_temperature=start,
        comfort_boundary=boundary,
        room_temperatures=unknown_closed_room,
    )
    assert c.slots[0].projected_hvac_load_kw > 0
    model["sources"][BED]["buckets"].clear()
    assert _room_coast_hours(c, model, mode, start, boundary) is None


@pytest.mark.parametrize("mode", ["heat", "cool", "off"])
def test_unmapped_mode_is_not_itself_a_direction_signal(mode):
    c = today(mode)
    c.climate_inputs = {}
    c.current_outdoor_temperature_c = None
    c.slots[16].outdoor_temperature_forecast_c = None
    c.current_hvac_temperature_c = 22.5
    assert equipment_direction(c, c.slots[16]) is None


def test_current_manual_override_and_unknown_occupancy_retain_authority():
    c = today(main=20, bed=20)
    opts = options(planner_enabled=True, dry_run=False, climate_control_enabled=True)
    for override, occupancy in [(True, OccupancyState.OCCUPIED), (False, OccupancyState.UNKNOWN)]:
        c.active_overrides = [Override("manual_hvac", "test", None, "manual")] if override else []
        c.occupancy_state = occupancy
        plan = DryRunPlanner(opts).create_plan(c)
        assert not [a for a in plan.actions if a.asset == ActionAsset.DAIKIN and a.kind == ActionKind.SET_HVAC]


def test_exact_recorded_tariff_snapshot_does_not_authorise_the_deployed_heat_24():
    c = today()
    # Retain the observed half-hour forecast and query-time distinction.
    c.slots = [DecisionSlot(datetime.fromisoformat(row["time"]), row["value"], 0, 0, 1) for row in LIVE["tariffs"]]
    c.current_outdoor_temperature_c = None
    assert mapped_direction(c, options(), {}, c.slots[2]) == LIVE["expected_mode"]
    assert c.climate_legacy_decision["direction"]["reason"] == LIVE["expected_reason"]
    assert LIVE["deployed_selection"]["reason"] == "existing_equipment_mode"
    assert HVACPlanningPolicy(options(), {})._next_hvac_period(c) is None


def test_qualified_passive_cooling_and_missing_prices_do_not_create_unnecessary_acquisition():
    from test_zone_temperature import ZONE, context, mature

    c = context()
    c.occupied_temperature_high_c = 23
    model = mature(value=1)
    model["sources"][ZONE]["buckets"]["passive"] = {
        "count": 12,
        "minutes": 60,
        "last_at": c.created_at.isoformat(),
        "rate_c_per_hour": -5,
    }
    for index, slot in enumerate(c.slots):
        if index < 12:
            slot.import_price = None
    # Cooling reaches the room goal unaided after an hour. Earlier starts have
    # incomplete prices; waiting must not turn this into a pointless command.
    opts = options(
        hvac_preconditioning_mode="cooling_only",
        planning_interval_minutes=5,
        hvac_precondition_lead_minutes=180,
        hvac_precondition_max_lead_minutes=180,
    )
    assert HVACPlanningPolicy(opts, model)._next_hvac_period(c) is None
    assert "comfort_target_reached" in c.climate_legacy_decision["rejected"]
    assert "forecast_gap" in c.climate_legacy_decision["rejected"]


def test_only_preparation_slots_with_sufficient_price_difference_qualify():
    from test_zone_temperature import ZONE, context, mature

    c = context()
    c.occupied_temperature_high_c = 23
    model = mature(value=5)
    model["sources"][ZONE]["buckets"]["passive"] = {
        "count": 12,
        "minutes": 60,
        "last_at": c.created_at.isoformat(),
        "rate_c_per_hour": 0.5,
    }
    for index, slot in enumerate(c.slots):
        slot.import_price = 0.05 if index < 6 else 0.2 if index < 36 else 0.35
    opts = options(
        hvac_preconditioning_mode="cooling_only",
        planning_interval_minutes=5,
        hvac_precondition_lead_minutes=180,
        hvac_precondition_max_lead_minutes=180,
    )
    candidate = HVACPlanningPolicy(opts, model)._next_hvac_period(c)
    assert candidate is not None
    assert candidate["mode"] == "cool"
    assert candidate["precondition_start"] < c.created_at + timedelta(minutes=30)
    assert candidate["period_start"] == c.created_at + timedelta(hours=3)


@pytest.mark.parametrize("policy", ["automatic", "cooling_only"])
@pytest.mark.parametrize("forecast", [None, 17, 22, 23, 30])
def test_mild_noon_cannot_start_on_tariff_or_weather_alone(policy, forecast):
    # December 30 observations with synthetic forecasts and a four-hour lead.
    c = today("off", main=22.48, bed=21.93)
    c.current_outdoor_temperature_c = 17.9
    c.current_hvac_temperature_c = 20
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = forecast
    opts = options(hvac_preconditioning_mode=policy, planner_enabled=True, dry_run=False, climate_control_enabled=True)
    plan = DryRunPlanner(opts).create_plan(c)
    status = plan.device_plans["climate"]["preconditioning"]
    assert status["reason"] == "room_demand_unproven"
    assert status["direction"]["current_outdoor_temperature_c"] == 17.9
    assert status["direction"]["peak_outdoor_temperature_c"] == forecast
    assert not any(a.asset == ActionAsset.DAIKIN for a in plan.actions)

    model = passive(c, 0.6)
    c.climate_inputs["thermal_model"] = model
    peak = c.slots[16]
    expected = "cool" if forecast == 30 else None
    assert mapped_direction(c, opts, model, peak) == expected
    if expected:
        action = HVACPlanningPolicy(opts, model)._hvac_lifecycle_actions(c, c.created_at, c.slots[1].valid_at)[0]
        peak.outdoor_temperature_forecast_c = 17
        assert "hvac_cooling_need_unproven" in ConstraintValidator(opts).validate_action(
            c,
            _plan(c.created_at, action),
            action,
            now=c.created_at,
        )


@pytest.mark.parametrize(
    "outdoor,forecast,drift,expected",
    [
        (31, 23, 0.6, "cool"),
        (31, 17, 0.6, None),
        (None, 23, 0.6, None),
        (10, 21.5, -0.5, "heat"),
        (30, 21.5, -0.5, None),
        (10, 30, -0.5, None),
    ],
)
def test_outdoor_support_for_predicted_crossing(outdoor, forecast, drift, expected):
    c = today("off", main=22, bed=22)
    c.current_outdoor_temperature_c = outdoor
    c.slots[16].outdoor_temperature_forecast_c = forecast
    assert mapped_direction(c, options(), passive(c, drift), c.slots[16]) == expected


def test_equipment_only_rechecks_forecast_before_cooling():
    c = today("off")
    c.climate_inputs = {}
    c.current_hvac_temperature_c = 23
    c.current_outdoor_temperature_c = 30
    opts = options(hvac_preconditioning_mode="cooling_only", planner_enabled=True, dry_run=False)
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = 32
    action = HVACPlanningPolicy(opts, {})._hvac_lifecycle_actions(c, c.created_at, c.slots[1].valid_at)[0]
    c.slots[16].outdoor_temperature_forecast_c = 18
    assert "hvac_cooling_need_unproven" in ConstraintValidator(opts).validate_action(
        c,
        _plan(c.created_at, action),
        action,
        now=c.created_at,
    )


def test_opposite_room_boundary_still_vetoes_an_incorrect_direction(monkeypatch):
    from custom_components.ha_energy_planner import planner_hvac

    c = today("off", main=25, bed=20)
    c.climate_inputs.pop("zone_topology")
    monkeypatch.setattr(planner_hvac, "fallback_direction", lambda *_: "cool")
    assert HVACPlanningPolicy(options(), {})._next_hvac_period(c) is None
    assert c.climate_legacy_decision["reason"] == "zone_comfort_boundary"


@pytest.mark.parametrize("mode,outdoor,drift", [("heat", 10, 1.5), ("cool", 32, -1.5)])
def test_delayed_equipment_preparation_is_redundant_after_passive_recovery(mode, outdoor, drift):
    c = today("off")
    c.climate_inputs = {}
    c.current_hvac_temperature_c = 22
    c.current_outdoor_temperature_c = outdoor
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = outdoor
    model = {
        "enabled": True,
        f"active_{mode}_rate_c_per_hour": {"sample_count": 12, "average": 3},
        "passive_indoor_drift_c_per_hour": {"sample_count": 12, "average": drift},
    }
    policy = HVACPlanningPolicy(options(), model)
    assert policy._next_hvac_period(c, earliest_start=c.slots[8].valid_at) is None
    assert c.climate_legacy_decision["rejected"]["comfort_target_reached"]["count"] == 16


def test_equipment_above_upper_limit_cannot_catch_up_after_only_cheap_slot():
    c = today("off")
    c.climate_inputs = {}
    c.current_hvac_temperature_c = 24.5
    c.current_outdoor_temperature_c = None
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = None
    for slot in c.slots[1:16]:
        slot.import_price = 0.31
    opts = options(hvac_precondition_min_price_delta=0.2, hvac_suppression_min_price_delta=0.2)
    model = {"enabled": True, "active_cool_rate_c_per_hour": {"sample_count": 12, "average": 4}}
    policy = HVACPlanningPolicy(opts, model)
    assert policy._next_hvac_period(c, earliest_start=c.slots[1].valid_at) is None
    assert "minimum_cycle" in c.climate_legacy_decision["rejected"]


@pytest.mark.parametrize(
    "temperature,deadline",
    [
        (None, None),
        (23, None),
        (23, "invalid"),
        (23, datetime(2026, 12, 30)),
    ],
)
def test_incomplete_queued_equipment_demand_cannot_borrow_current_slot(temperature, deadline):
    c = today("off")
    c.climate_inputs = {}
    c.current_hvac_temperature_c = temperature
    c.current_outdoor_temperature_c = 30
    c.slots[0].outdoor_temperature_forecast_c = 32
    desired = {"hvac_mode": "cool", "phase": "preconditioning", "target_temperature": 21}
    if deadline is not None:
        desired["period_start"] = deadline
    action = _action(c.created_at, ActionAsset.DAIKIN, ActionKind.SET_HVAC, desired)
    validator = ConstraintValidator(options(planner_enabled=True, dry_run=False))
    assert "hvac_cooling_need_unproven" in validator.validate_action(
        c,
        _plan(c.created_at, action),
        action,
        now=c.created_at,
    )


@pytest.mark.parametrize("mapped", [True, False])
def test_repeated_current_observation_is_not_peak_weather(mapped):
    c = today("off", main=22, bed=22)
    if not mapped:
        c.climate_inputs = {}
    c.current_hvac_temperature_c = 22
    c.current_outdoor_temperature_c = 32
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = 32
    opts = options(hvac_preconditioning_mode="cooling_only")
    policy = HVACPlanningPolicy(opts, passive(c, 0.6) if mapped else {})
    assert policy._next_hvac_period(c) is not None
    c.weather_evidence = {"source_type": "point_value_repeated"}
    assert policy._next_hvac_period(c) is None


@pytest.mark.parametrize("temperature,outdoor", [(24, 17.9), (21, 30)])
@pytest.mark.parametrize("repeated", [False, True])
def test_missing_forecast_does_not_turn_comfort_boundary_into_demand(temperature, outdoor, repeated):
    c = today("off")
    c.climate_inputs = {}
    c.current_hvac_temperature_c = temperature
    c.current_outdoor_temperature_c = outdoor
    if repeated:
        c.weather_evidence = {"source_type": "point_value_repeated"}
    for slot in c.slots:
        slot.outdoor_temperature_forecast_c = outdoor if repeated else None
    assert HVACPlanningPolicy(options(), {})._next_hvac_period(c) is None


def test_missing_peak_leaves_room_projection_unknown_even_with_recent_drift():
    c = today("off", main=22, bed=22)
    assert mapped_direction(c, options(), passive(c, 0.6), None) is None
    room = c.climate_legacy_decision["direction"]["rooms"][MAIN]
    assert room["recent_passive_drift_c_per_hour"] == 0.6
    assert room["projected_peak_temperature"] is None
