"""Verify vehicle stop authority and whole-schedule sensor evidence."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.util import dt as dt_util
from test_ai_green_windows import _at, _schedule
from test_ai_schedule import _NOW, _OPTIONS
from test_ev_dispatch import CHARGER, dispatch_setup
from test_ev_modes import AUTO, CAP, GREEN, GREEN_OPERATION, NOW, OFF, context

from custom_components.ha_energy_planner.ai_projection import project
from custom_components.ha_energy_planner.ai_schedule import ScheduleError
from custom_components.ha_energy_planner.models import InputHealth
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.vehicle_entities import METRICS, VehicleMetric


def _metrics(ctx, plan):
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="site"),
        _last_decision_context=ctx,
        data=plan,
        store=SimpleNamespace(data={}),
        executor=SimpleNamespace(ev_start_limit_feedback=None),
    )
    car = {"id": ctx.ev_vehicle_id, "name": "Car"}
    metrics = {key: VehicleMetric(coordinator, car, key) for key in METRICS}
    assert metrics["current_limit"].device_class == SensorDeviceClass.CURRENT
    assert metrics["solar_surplus"].device_class == SensorDeviceClass.POWER
    return {key: entity.native_value for key, entity in metrics.items()}


@pytest.mark.parametrize("missing", ["current_ev_soc_percent", "ev_target_soc_percent"])
def test_off_preserves_stop_without_estimates(missing):
    planner = DryRunPlanner(_OPTIONS)
    ctx = context(OFF)
    ctx.ev_charging = True
    setattr(ctx, missing, None)
    ctx.input_health = InputHealth.DEGRADED
    ctx.input_issues.append("ev_soc_entity_unavailable")
    for plan in (
        planner.create_plan(ctx),
        project(planner, ctx, None, status="ai_timeout")[0],
        project(planner, ctx, _schedule(), status="ai_accepted")[0],
    ):
        desired = plan.next_action.desired_state
        assert not desired["charging_required_now"] and "power_limit" not in desired
        assert desired["target_soc_percent"] == ctx.ev_target_soc_percent
        assert _metrics(ctx, plan)["departure_soc"] == ctx.current_ev_soc_percent
    for mode in (GREEN, NOW):
        ctx.ev_evidence["vehicle_mode"] = mode
        assert not planner.create_plan(ctx).actions
        assert not project(planner, ctx, None, status="ai_timeout")[0].actions
    ctx.ev_evidence["vehicle_mode"] = OFF
    ctx.ev_policy_allowed = False
    assert not planner.create_plan(ctx).actions
    assert not project(planner, ctx, None, status="ai_timeout")[0].actions


@pytest.mark.parametrize("armed", [False, True])
def test_missing_soc_off_stops_external_charge_only_when_armed(monkeypatch, armed):
    executor, ctx, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    monkeypatch.setattr(dt_util, "utcnow", lambda: ctx.created_at)
    executor.operator_arm_confirmed = lambda: armed
    executor.hass.states.values[CHARGER] = "on"
    ctx.ev_charging = True
    ctx.ev_evidence["vehicle_mode"] = OFF
    ctx.current_ev_soc_percent = None
    ctx.input_health = InputHealth.DEGRADED
    ctx.input_issues.append("ev_soc_entity_unavailable")
    plan = DryRunPlanner(executor.options).create_plan(ctx)
    asyncio.run(executor.async_evaluate(plan, ctx))
    assert executor.hass.states.values[CHARGER] == ("off" if armed else "on")


@pytest.mark.parametrize("operation", [GREEN_OPERATION, "charge_ev"])
def test_ai_future_window_only_projects_charging(operation):
    ctx = context(AUTO)
    ctx.ev_target_soc_percent = 41
    plan, _ = project(DryRunPlanner(_OPTIONS), ctx, _schedule((operation, 10, 55)), status="ai_accepted")
    values = _metrics(ctx, plan)
    assert values["status"] == "waiting"
    assert "scheduled" in values["charging_decision"]
    assert values["departure_soc"] == 41
    desired = plan.next_action.desired_state
    assert values["estimated_completion"] == _at(10) + timedelta(
        hours=1 / (desired["projected_load_kw_now"] * desired["soc_per_kwh"])
    )


def test_retained_window_and_no_action_use_projected_readiness():
    ctx = context()
    ctx.ev_target_soc_percent = 41
    planner = DryRunPlanner(_OPTIONS)
    plan, _ = project(planner, ctx, _schedule(), status="ai_accepted")
    assert _metrics(ctx, plan)["charging_decision"] == "No charging scheduled"
    ctx.ev_charging = True
    ctx.ev_evidence["ai_reserved_ev_kw"] = 4.6
    plan, _ = project(planner, ctx, _schedule((GREEN_OPERATION, 0, 55)), status="ai_accepted",
                      active_ends={"vehicle": _at(55)})
    assert not plan.actions
    values = _metrics(ctx, plan)
    assert values["status"] == "charging"
    assert "in progress" in values["charging_decision"]
    assert values["departure_soc"] == 41
    assert values["estimated_completion"] == _NOW + timedelta(hours=1 / (4.6 * _OPTIONS["ev_soc_per_kwh"]))


@pytest.mark.parametrize(("requested", "amps", "rate"), [
    (2.3, 20, 2.3), (4.6, 10, 2.3), (4.6, None, 0), (None, 20, 0),
])
def test_retained_green_readiness_separates_delivery_from_reserved_peak(requested, amps, rate):
    ctx = context(AUTO, ai_soc_per_kwh=1.0, ai_reserved_ev_kw=4.6,
                  power_capability=replace(CAP, current=amps) if amps else None)
    ctx.ev_charging = True
    ctx.ev_ready_by = "00:30"
    ctx.ev_target_soc_percent = 42
    intent = {"vehicle_mode": GREEN, "projected_load_kw_now": requested}
    plan, projected = project(
        DryRunPlanner(_OPTIONS), ctx, _schedule(), status="ai_accepted",
        active_ends={"vehicle": _at(45)}, active_windows={"vehicle": {"intent": intent}},
    )
    values = _metrics(ctx, plan)
    assert values["departure_soc"] == 40 + rate / 2
    assert values["estimated_completion"] is None
    assert projected.slots[0].projected_ev_load_kw >= 4.6


def test_automatic_sensors_report_schedule_instead_of_maximum_capacity():
    ctx = context(AUTO)
    ctx.ev_target_soc_percent = 41
    plan = DryRunPlanner(_OPTIONS).create_plan(ctx)
    values = _metrics(ctx, plan)
    desired = plan.next_action.desired_state
    assert values["departure_soc"] == desired["optimization"]["projected_departure_soc"] == 41
    assert values["estimated_completion"].isoformat() == desired["optimization"]["expected_completion"]


@pytest.mark.parametrize("owned", [False, True])
def test_green_departure_soc_excludes_energy_after_ready_by(owned):
    ctx = context(ai_soc_per_kwh=1.0)
    ctx.ev_ready_by = "00:10"
    ctx.ev_target_soc_percent = 42
    if owned:
        ctx.ev_charging = True
        ctx.ev_evidence["ai_reserved_ev_kw"] = 4.6
    plan, _ = project(
        DryRunPlanner(_OPTIONS), ctx, _schedule((GREEN_OPERATION, 0, 45)), status="ai_accepted",
        active_ends={"vehicle": _at(45)} if owned else {},
    )
    values = _metrics(ctx, plan)
    assert values["departure_soc"] == round(40 + 4.6 / 6, 3)
    assert plan.device_plans["ev"]["ai_readiness"]["shortfall_percent"] == round(2 - 4.6 / 6, 3)
    assert values["estimated_completion"] == _NOW + timedelta(hours=2 / 4.6)


@pytest.mark.parametrize("owned", [False, True])
def test_late_green_completion_prevents_another_window(owned):
    ctx = context(ai_soc_per_kwh=1.0)
    ctx.ev_ready_by = "00:05"
    ctx.ev_target_soc_percent = 41
    if owned:
        ctx.ev_charging = True
        ctx.ev_evidence["ai_reserved_ev_kw"] = 4.6
    planner = DryRunPlanner(dict(_OPTIONS, ev_min_dwell_minutes=0))
    schedule = _schedule((GREEN_OPERATION, 0, 30), (GREEN_OPERATION, 30, 60))
    ends = {"vehicle": _at(30)} if owned else {}
    with pytest.raises(ScheduleError, match="ai_ev_target_reached_or_invalid"):
        project(planner, ctx, schedule, status="ai_accepted", active_ends=ends)
    ctx.ev_target_soc_percent = 44
    plan, _ = project(planner, ctx, schedule, status="ai_accepted", active_ends=ends)
    values = _metrics(ctx, plan)
    assert values["departure_soc"] == round(40 + 4.6 / 12, 3)
    assert values["estimated_completion"] == _NOW + timedelta(hours=4 / 4.6)
