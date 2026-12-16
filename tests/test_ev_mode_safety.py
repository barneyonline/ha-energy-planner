"""EV mode boundaries during provider outages and driver-initiated amp changes."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.util import dt as dt_util
from test_ai_green_windows import _schedule
from test_ai_schedule import _NOW, _OPTIONS
from test_coordinator import FakeState, _owned_charging_coordinator
from test_ev_dispatch import CHARGER, dispatch_setup
from test_ev_modes import CAP, GREEN, NOW, OFF, context

from custom_components.ha_energy_planner.ai_projection import project
from custom_components.ha_energy_planner.ai_schedule import ScheduleError
from custom_components.ha_energy_planner.const import (
    CONF_EV_CONNECTED,
    CONF_EV_SMART_CHARGING_TARGET_SOC,
    CONF_EV_SOC,
)
from custom_components.ha_energy_planner.planner import DryRunPlanner


@pytest.mark.parametrize("source", ["deterministic", "ai_timeout", "ai_accepted"])
@pytest.mark.parametrize("armed", [True, False])
def test_off_survives_battery_floor_and_existing_site_overload(monkeypatch, source, armed):
    executor, ctx, _, _ = dispatch_setup([0.1, 0.8, 0.8, 0.8])
    monkeypatch.setattr(dt_util, "utcnow", lambda: ctx.created_at)
    executor.operator_arm_confirmed = lambda: armed
    executor.hass.states.values[CHARGER] = "on"
    ctx.ev_charging = True
    ctx.current_battery_soc_percent = 0
    ctx.ev_evidence.update(vehicle_mode=OFF, has_battery=True)
    ctx.slots[0].baseline_load_forecast_kw = 100
    planner = DryRunPlanner(executor.options)
    if source == "deterministic":
        plan = planner.create_plan(ctx)
    else:
        schedule = _schedule() if source == "ai_accepted" else None
        plan, ctx = project(planner, ctx, schedule, status=source)
    assert plan.next_action.desired_state["vehicle_mode"] == OFF
    asyncio.run(executor.async_evaluate(plan, ctx))
    assert executor.hass.states.values[CHARGER] == ("off" if armed else "on")


def test_site_overload_still_blocks_local_charge_now():
    ctx = context(NOW)
    ctx.slots[0].baseline_load_forecast_kw = 100
    planner = DryRunPlanner(_OPTIONS)
    with pytest.raises(ScheduleError, match="grid_import_limit_exceeded"):
        project(planner, ctx, _schedule(), status="ai_accepted")
    assert not project(planner, ctx, None, status="ai_timeout")[0].actions


class _Connected(FakeState):
    last_changed = _NOW - timedelta(hours=1)


@pytest.mark.parametrize("scenario", [
    None, "target", "expired", "late", "replug", "changed_cap", "wrong_vehicle", "off", "price",
    "overload", "no_load", "no_reservation", "no_override", "vehicle_limit", "provider", "revoked", "regular",
    "brief_gap", "ai_gap", "late_gap", "missing_hold",
])
def test_driver_amp_restart_requires_current_owned_green_lease(monkeypatch, scenario):
    now = _NOW + timedelta(seconds=61 if scenario in {"late", "late_gap"} else 30)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    owner = _owned_charging_coordinator(now)
    owner.entry.data.update({
        CONF_EV_CONNECTED: "binary_sensor.plug", CONF_EV_SOC: "sensor.soc",
        CONF_EV_SMART_CHARGING_TARGET_SOC: "sensor.target", "ev_power_limit_entity": CAP.entity_id,
    })
    owner.entry.options.update(ev_price_limit_enabled=True, ev_max_import_price=0.2)
    connected = _Connected("on")
    owner.hass.states.values.update({
        "binary_sensor.plug": connected, "sensor.soc": "40", "sensor.target": "80", CAP.entity_id: str(CAP.current),
    })
    ownership = owner.store.data["ownership"]
    ownership["ev_smart_charging_command_entity_id"] = "switch.ev"
    ownership["ev_smart_charging_control_topology"]["ev_power_limit_entity"] = CAP.entity_id
    manual = scenario not in {"brief_gap", "ai_gap", "late_gap"}
    until = (_NOW + timedelta(minutes=60 if manual else 20)).isoformat()
    ctx = context(external_hold=manual, green_hold_until=until)
    if not manual:
        ctx.ev_evidence["green_paused_at"] = _NOW.isoformat()
    if scenario == "late_gap":
        ctx.created_at = _NOW + timedelta(seconds=50)
    ctx.ev_vehicle_id = None
    owner._last_decision_context = ctx
    owner._ev_allocation_deadline = _NOW + timedelta(minutes=10)
    owner.store.data["vehicle_modes"] = {"dedicated": GREEN}
    owner.store.data["ev_green_runtime"] = {
        "key": "dedicated", "entity": CAP.entity_id, "amps": CAP.current, "manual": manual, "until": until,
    }
    owner.executor.live_load_slot = lambda ctx: None if scenario == "no_load" else ctx.slots[0]
    owner.executor.ai_grid_capacity = lambda: (4, 0, 10)
    owner.data = DryRunPlanner(owner.planner_options).create_plan(ctx)
    assert not any(a.asset == "ev" for a in owner.data.actions)
    if scenario == "target":
        owner.hass.states.values["sensor.soc"] = "80"
    elif scenario == "expired":
        owner._ev_allocation_deadline = now
    elif scenario == "replug":
        connected.last_changed = now
    elif scenario == "changed_cap":
        owner.hass.states.values[CAP.entity_id] = "16"
    elif scenario == "wrong_vehicle":
        owner.store.data["ev_green_runtime"]["key"] = "other"
    elif scenario == "off":
        owner.store.data["vehicle_modes"]["dedicated"] = OFF
    elif scenario == "price":
        ctx.slots[0].import_price = 1.0
    elif scenario == "overload":
        owner.executor.ai_grid_capacity = lambda: (4, 11, 10)
    elif scenario == "no_reservation":
        owner.executor.ai_grid_capacity = lambda: (0, 0, 10)
    elif scenario == "missing_hold":
        ctx.ev_evidence.pop("green_hold_until")
    elif scenario == "no_override":
        ctx.ev_evidence["external_hold"] = False
    elif scenario == "vehicle_limit":
        owner.entry.options["dedicated_ev_charge_rate_kw"] = 2
    elif scenario in {"provider", "revoked", "regular", "ai_gap"}:
        owner.data.decision_audit = {"source": "ai"}
        owner._ai_plan_current = lambda plan: scenario != "revoked"
        owner.store.data["vehicle_modes"] = {}
        ownership["ai_control_ends"] = {"ev": {
            "start": (_NOW - timedelta(minutes=5)).isoformat(),
            "end": owner._ev_allocation_deadline.isoformat(),
            "intent": {"vehicle_mode": GREEN if scenario != "regular" else None,
                       "target_soc_percent": 80, "projected_load_kw_now": 4},
        }}
        ctx.ev_evidence["ai_reserved_ev_kw"] = 4
        ctx.slots[0].projected_ev_load_kw = 4
    result = asyncio.run(owner._async_compensate_ev_auto_start(require_unowned=True))
    expected_stop = scenario not in {None, "provider", "brief_gap", "ai_gap"}
    assert bool(owner.executor.ev_auto_start_compensations) == expected_stop
    assert (result is not None) == expected_stop
