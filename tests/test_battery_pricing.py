"""Whole-minute battery economics under split forecasts and site constraints."""

from datetime import timedelta

import pytest
from test_battery_import import BOTH, NOW, OPTIONS, home

from custom_components.ha_energy_planner.battery_export import recommendation
from custom_components.ha_energy_planner.const import CONF_BATTERY_MIN_SOC_PERCENT, CONF_PLANNING_HORIZON_HOURS


def test_buy_only_the_two_minutes_needed():
    context = home(.50, .90)
    context.slots[-1].baseline_load_forecast_kw = 2.4
    advice = recommendation(context, OPTIONS, [])
    window, = advice["windows"]
    assert window["end"] == (NOW + timedelta(minutes=2)).isoformat()
    assert window["purchase_cost"] == pytest.approx(.10)
    assert window["avoided_import_cost"] == pytest.approx(.18)
    assert window["incremental_wear"] == pytest.approx(.01)
    assert window["net_benefit"] == pytest.approx(.07)
    assert advice["net_benefit"] == pytest.approx(.07)


def test_partial_minute_and_gap_before_departure():
    context = home(-1, -2, -3)
    context.created_at = context.slots[0].valid_at = NOW + timedelta(seconds=1)
    context.slots.pop(1)
    advice = recommendation(context, OPTIONS, [])
    assert advice["windows"][0]["start"] == (NOW + timedelta(minutes=1)).isoformat()
    assert advice["net_benefit"] == pytest.approx(.4)
    assert advice["coverage_shortfall_hours"] == pytest.approx(24 - 299/3600)
    context.ev_target_soc_percent = 80
    context.ev_ready_by = "00:06"
    assert recommendation(context, OPTIONS, [])["status"] == "withheld"
    context.ev_ready_by = "00:05"
    context.slots[0].expected_ev_kw = 4
    context.slots[0].expected_ev_until = NOW + timedelta(seconds=91)
    advice = recommendation(context, OPTIONS, [])
    assert advice["windows"][0]["start"] == (NOW + timedelta(minutes=2)).isoformat()
    assert advice["net_benefit"] == pytest.approx(.3)


def test_window_summary_bounds_and_horizon():
    context = home(*([-1] * 25), soc=10)
    advice = recommendation(context, OPTIONS, [])
    window, = advice["windows"]
    assert window["interval_count"] == 18
    assert len(window["intervals"]) == 12
    assert window["grid_import_kwh"] == pytest.approx(9)
    assert advice["deliverable_kwh"] == pytest.approx(9)
    short = recommendation(context, {**OPTIONS, CONF_PLANNING_HORIZON_HOURS: 1}, [])
    assert short["net_benefit"] == pytest.approx(6)


def test_no_paid_top_up_just_for_residual_value():
    context = home(.9, .1, soc=20)
    context.slots[0].export_price = 2
    advice = recommendation(context, BOTH, [])
    sale, = advice["windows"]
    assert sale["operation"] == "dtg"
    assert sale["terminal_cost"] == pytest.approx(.25)
    assert sale["net_benefit"] == pytest.approx(.725)


def test_unrepresentable_limits_and_ambiguous_tariffs():
    context = home(-1, soc=0)
    context.slots[0].end_at = NOW + timedelta(minutes=4)
    assert recommendation(context, {**OPTIONS, CONF_BATTERY_MIN_SOC_PERCENT: 0}, [])["status"] == "retain"
    context.export_limit = {"reason": "export_tariff_ambiguous_duration"}
    assert recommendation(context, OPTIONS, [])["status"] == "withheld"


def test_first_interval_power_excludes_solar_and_household_flows():
    context = home(-1, -1)
    context.slots[0].pv_forecast_kw = 1.5
    charge, = recommendation(context, OPTIONS, [])["windows"]
    assert charge["expected_direction_kw"] == pytest.approx(4.5)
    context = home(.1, soc=50)
    context.slots[0].baseline_load_forecast_kw = 2
    context.slots[0].export_price = 2
    context.battery_export_evidence["schedule_ready"] = ["dtg"]
    sale, = recommendation(context, BOTH, [])["windows"]
    assert sale["expected_direction_kw"] == pytest.approx(4)
    context = home(.01, .9, soc=15)
    for slot in context.slots:
        slot.baseline_load_forecast_kw = 6
    hold, = recommendation(context, OPTIONS, [])["windows"]
    assert hold["expected_direction_kw"] == 0
    assert hold["expected_household_net_kw"] == 6


def test_grid_sale_reports_concurrent_solar_but_only_credits_incremental_export():
    context = home(.1, soc=100)
    context.slots[0].pv_forecast_kw = 3
    context.slots[0].export_price = 2
    sale, = recommendation(context, BOTH, [])["windows"]
    assert sale["battery_to_grid_kwh"] == pytest.approx(.5)
    assert sale["net_grid_kwh"] == pytest.approx(.75)
    assert sale["intervals"][0]["net_grid_kwh"] == pytest.approx(.75)
    assert sale["net_grid_kw"] == pytest.approx(9)
    assert sale["gross_revenue"] == pytest.approx(1.5)
    assert sale["feed_in"] == pytest.approx(2)
    assert sale["incremental_revenue"] == pytest.approx(1)
    assert sale["net_benefit"] == pytest.approx(.925)


def test_reprice_owned_partial_interval_instead_of_historical_gain():
    context = home(-.08)
    owned = {"schedule_type": "cfg", "limit": 14, "gain": 9.,
             "start": (NOW + timedelta(minutes=1)).isoformat(), "end": (NOW + timedelta(minutes=4)).isoformat()}
    context.battery_export_evidence["incumbent"] = owned
    advice = recommendation(context, OPTIONS, [])
    assert advice["incumbent_gain"] == pytest.approx(.024)
    assert advice["net_benefit"] == pytest.approx(.024)
    assert advice["windows"][0]["start"] == owned["start"]
    assert advice["windows"][0]["end"] == owned["end"]
    context.slots[0].import_price = -.25
    advice = recommendation(context, OPTIONS, [])
    assert advice["incumbent_gain"] == pytest.approx(.075)
    assert advice["net_benefit"] == pytest.approx(.125)
    context.slots[0].import_price = .2
    assert recommendation(context, OPTIONS, [])["incumbent_gain"] == 0


def test_reprice_remaining_owned_minutes_and_reject_invalid_schedules():
    context = home(-.05)
    context.created_at = context.slots[0].valid_at = NOW + timedelta(seconds=45)
    owned = {"schedule_type": "cfg", "limit": 15, "start": NOW.isoformat(), "end": context.slots[0].end_at.isoformat()}
    for change in ({"end": "bad"}, {"limit": 10}, {"schedule_type": "dtg"},
                   {"end": (NOW + timedelta(minutes=6)).isoformat()}):
        context.battery_export_evidence["incumbent"] = {**owned, **change}
        assert recommendation(context, OPTIONS, [])["incumbent_gain"] == 0
    context.battery_export_evidence["incumbent"] = owned
    assert recommendation(context, OPTIONS, [])["incumbent_gain"] == pytest.approx(.02125)
    context.battery_export_evidence["other_ev_kw"] = 4
    assert recommendation(context, OPTIONS, [])["incumbent_gain"] == 0


def test_legacy_sale_starts_on_whole_minute():
    from custom_components.ha_energy_planner.const import CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED

    context = home(.1, soc=50)
    context.created_at = context.slots[0].valid_at = NOW + timedelta(seconds=40)
    context.slots[0].export_price = 2
    advice = recommendation(context, {**BOTH, CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED: False}, [])
    assert advice["windows"][0]["start"] == (NOW + timedelta(minutes=1)).isoformat()
    assert advice["deliverable_kwh"] == pytest.approx(3.6)


def test_active_export_reprices_fractional_final_minute():
    context = home(.1, soc=50)
    context.created_at = context.slots[0].valid_at = NOW + timedelta(minutes=4, seconds=15)
    context.slots[0].export_price = 2
    context.battery_export_evidence["incumbent"] = {
        "schedule_type": "dtg", "limit": 45, "start": NOW.isoformat(), "end": context.slots[0].end_at.isoformat(),
    }
    advice = recommendation(context, BOTH, [])
    assert advice["incumbent_gain"] == pytest.approx(.075 * (2 - .05 - .1))
