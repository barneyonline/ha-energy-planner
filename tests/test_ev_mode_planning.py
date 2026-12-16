"""Physical boundaries for local and provider-requested vehicle operations."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_ai_schedule import _NOW, _OPTIONS
from test_ev_modes import CAP, context

from custom_components.ha_energy_planner.ev_modes import GREEN, NOW, OFF, green_capacities, mode_action, vehicle_ready


def test_partial_hold_does_not_extend_higher_current():
    ctx = context(green_hold_until=(_NOW + timedelta(minutes=13)).isoformat())
    ctx.ev_charging = True
    ctx.slots[3].pv_forecast_kw = 3.5
    desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
    boundary = (_NOW + timedelta(minutes=13)).isoformat()
    assert desired["allocated_slots"][2]["interval_end"] == boundary
    assert desired["allocated_slots"][3]["interval_start"] == boundary
    assert desired["allocated_slots"][3]["charge_kw"] == pytest.approx(2.30)
    assert desired["allocation_run_end"] == boundary
    assert ctx.slots[2].projected_ev_load_kw == pytest.approx(3.45)


def test_provider_window_keeps_one_rate_until_completion_or_expiry():
    end = _NOW + timedelta(minutes=55)
    ctx = context()
    ctx.slots[9].pv_forecast_kw = 3.5
    desired = mode_action(ctx, _OPTIONS, GREEN, end=end).desired_state
    assert desired["power_limit"]["value"] == 10
    assert desired["allocation_run_end"] == end.isoformat()
    assert all(row["charge_kw"] == pytest.approx(2.30) for row in desired["allocated_slots"])
    ctx.ev_charging = True
    held = (_NOW + timedelta(minutes=13)).isoformat()
    ctx.ev_evidence["green_hold_until"] = held
    assert mode_action(ctx, _OPTIONS, GREEN, end=end).desired_state["allocation_run_end"] == held
    ctx.slots[9].pv_forecast_kw = 7
    renewed = mode_action(ctx, _OPTIONS, GREEN, end=end).desired_state
    assert renewed["allocation_run_end"] == end.isoformat()
    assert all(row["charge_kw"] == pytest.approx(3.45) for row in renewed["allocated_slots"])


def test_external_hold_survives_enphase_pause_but_yields_to_price_and_off():
    ctx = context(external_hold=True, green_hold_until=(_NOW + timedelta(hours=1)).isoformat())
    assert mode_action(ctx, _OPTIONS, GREEN).desired_state["preserve_current"]
    assert not mode_action(ctx, _OPTIONS, OFF).desired_state["preserve_current"]
    limits = dict(_OPTIONS, ev_price_limit_enabled=True, ev_max_import_price=0.10)
    desired = mode_action(ctx, limits, GREEN).desired_state
    assert not desired["preserve_current"] and not desired["charging_required_now"]
    ctx.ev_charging = True
    assert not mode_action(ctx, limits, GREEN).desired_state["charging_required_now"]


def test_whole_current_and_preconditioning_headroom():
    ctx = context()
    assert vehicle_ready(ctx)
    ctx.ev_charging = True
    for mode in (GREEN, NOW):
        desired = mode_action(ctx, _OPTIONS, mode).desired_state
        assert desired["observed_amps"] == CAP.current
        assert desired["enphase_restart"]
    assert not mode_action(ctx, _OPTIONS, "corrupt").desired_state["charging_required_now"]
    ctx.current_ev_soc_percent = 80
    desired = mode_action(ctx, dict(_OPTIONS, ev_keep_charger_on=True), GREEN).desired_state
    assert desired["projected_load_kw_now"] == ctx.slots[0].projected_ev_load_kw == _OPTIONS["ev_charge_rate_kw"]
    assert desired["power_limit"]["value"] == CAP.current
    ctx.ev_connected = False
    assert not vehicle_ready(ctx)


def test_green_capacity_rejects_incompatible_limits_and_battery_loss():
    ctx = context(power_capability=replace(CAP, step=0.5))
    assert not any(green_capacities(ctx, _OPTIONS))
    assert not mode_action(ctx, _OPTIONS, NOW).desired_state["charging_required_now"]
    ctx = context(has_battery=True)
    ctx.current_battery_soc_percent = None
    assert not any(green_capacities(ctx, _OPTIONS))


def test_shared_battery_can_take_the_unused_ev_share():
    ctx = context(has_battery=True, surplus=6)
    ctx.current_battery_soc_percent = 98.5
    options = dict(
        _OPTIONS, green_priority="shared", battery_usable_capacity_kwh=10, battery_round_trip_efficiency_percent=100
    )
    # The initial 2 kW cannot sustain the minimum current on the EV half.
    # All 2 kW goes to the battery, enough to fill 0.15 kWh in five minutes.
    ctx.slots[0].pv_forecast_kw = 3
    desired = mode_action(ctx, options, GREEN).desired_state
    assert not desired["charging_required_now"]
    assert desired["allocated_slots"][0]["charge_kw"] == pytest.approx(26 * CAP.kw_per_unit)


def test_later_green_start_can_finish_its_hold_after_departure():
    ctx = context()
    ctx.ev_ready_by = "00:20"
    ctx.slots[0].pv_forecast_kw = 0
    desired = mode_action(ctx, _OPTIONS, GREEN).desired_state
    allocations = desired["allocated_slots"]
    assert allocations[0]["interval_start"] == (_NOW + timedelta(minutes=5)).isoformat()
    assert allocations[-1]["interval_end"] == (_NOW + timedelta(minutes=36)).isoformat()
    assert desired["max_attainable_soc_percent"] == pytest.approx(40 + 0.25 * 4.6 * _OPTIONS["ev_soc_per_kwh"])


@pytest.mark.parametrize("running", [False, True])
def test_local_green_respects_longer_dwell_at_planning_and_dispatch(running):
    from custom_components.ha_energy_planner.ai_ownership import acquisition_rejection

    options = dict(_OPTIONS, ev_min_dwell_minutes=60, green_hold_minutes=30)
    ctx = context()
    ctx.ev_charging = running
    slots = ctx.slots
    ctx.slots = slots[:7]
    assert not mode_action(ctx, options, GREEN).desired_state["charging_required_now"]

    ctx.slots = [*slots, replace(slots[-1], valid_at=_NOW + timedelta(minutes=60))]
    action = mode_action(ctx, options, GREEN)
    assert action.desired_state["green_adjustment"] is running
    assert action.desired_state["allocation_run_end"] == (_NOW + timedelta(minutes=61)).isoformat()
    assert acquisition_rejection(action, _NOW + timedelta(minutes=1), options) is None
    assert acquisition_rejection(action, _NOW + timedelta(seconds=61), options) == "ev_allocation_expired"

    ctx.ev_target_soc_percent = 41
    finishing = mode_action(ctx, options, GREEN)
    desired = finishing.desired_state
    assert desired["allocation_run_end"] == desired["optimization"]["estimated_completion"]
    assert acquisition_rejection(finishing, _NOW, options) is None


def test_idle_start_reserves_handover_time_before_the_full_hold():
    from custom_components.ha_energy_planner.ai_ownership import acquisition_rejection

    ctx = context()
    ctx.slots = ctx.slots[:6]
    assert not mode_action(ctx, _OPTIONS, GREEN).desired_state["charging_required_now"]
    ctx.slots.append(replace(ctx.slots[-1], valid_at=_NOW + timedelta(minutes=30)))
    action = mode_action(ctx, _OPTIONS, GREEN)
    assert action.desired_state["charging_required_now"]
    assert acquisition_rejection(action, _NOW + timedelta(seconds=60), _OPTIONS) is None
    assert acquisition_rejection(action, _NOW + timedelta(seconds=61), _OPTIONS) == "ev_allocation_expired"
