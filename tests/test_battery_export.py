"""Full-power discharge counterfactuals never enter the command stream."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.ha_energy_planner import enphase_export_limit
from custom_components.ha_energy_planner.ai_advisor import _build_prompt
from custom_components.ha_energy_planner.battery_export import recommendation
from custom_components.ha_energy_planner.calendar import calendar_event_records
from custom_components.ha_energy_planner.const import (
    CONF_BATTERY_MAX_DISCHARGE_KW,
    CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT,
    CONF_BATTERY_SOC,
    CONF_BATTERY_WEAR_COST,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_ENTITY,
    CONF_ENPHASE_PROFILE,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_PLANNER_ENABLED,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.inputs import InputManager
from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot, InputHealth, OccupancyState
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.sensor import _battery_advice
from custom_components.ha_energy_planner.storage import PlannerStore, _normalize_loaded_data

NOW = datetime(2026, 10, 3, 15, 30, tzinfo=UTC)  # Across the Melbourne spring transition.
OPTIONS = {**DEFAULT_OPTIONS, CONF_PLANNER_ENABLED: True, CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED: True,
           CONF_BATTERY_MAX_DISCHARGE_KW: 4, CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT: 100}


def home(*prices, soc=50):
    slots = [DecisionSlot(NOW + timedelta(minutes=i * 30), .2, price, 0, 0,
                          end_at=NOW + timedelta(minutes=(i + 1) * 30)) for i, price in enumerate(prices)]
    return DecisionContext(NOW, "home", slots, soc, None, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
                           battery_export_evidence={"load_excludes_ev": True, "load_excludes_hvac": True},
                           current_enphase_profile="Self", enphase_self_consumption_profile="Self",
                           enphase_ai_profile="AI", local_timezone="Australia/Melbourne")


def advice(context, options=OPTIONS):
    return recommendation(context, options, [])


def test_competing_spikes_and_residual_value():
    context = home(.35, -.05, 1, .80, 0)
    result = advice(context)
    assert result["status"] == "planned"
    assert [w["start"] for w in result["windows"]] == [
        (NOW + timedelta(minutes=i)).isoformat() for i in range(60, 120, 5)
    ]
    assert result["windows"][-1]["end_soc_percent"] == pytest.approx(10)
    assert result["net_benefit"] == pytest.approx(3.60 - .20 - .80)
    assert sum(w["net_benefit"] for w in result["windows"]) == pytest.approx(result["net_benefit"])
    assert result["realised_benefit"] is None
    context.slots[0].export_price = 10
    assert advice(context)["windows"][0]["start"] == NOW.isoformat()
    for slot in context.slots:
        slot.export_price = 0
    assert advice(context)["status"] == "retain"


@pytest.mark.parametrize("field", ["baseline_load_forecast_kw", "projected_ev_load_kw", "projected_hvac_load_kw"])
def test_overnight_commitments_beat_immediate_sale(field):
    context = home(.70, 0, soc=30)
    context.climate_inputs["load_excludes_hvac"] = True
    setattr(context.slots[1], field, 4)
    context.slots[1].import_price = 1.2
    assert advice(context)["status"] == "retain"
    assert "$0.40 in later imports" in advice(context)["reason"]
    context.slots[1].import_price = -.10
    windows = advice(context)["windows"]
    assert sum(w["replacement_import_cost"] for w in windows) == pytest.approx(-.20)
    assert sum(w["incremental_wear"] for w in windows) == pytest.approx(0)
    assert sum(w["net_benefit"] for w in windows) == pytest.approx(1.60)
    context.battery_export_evidence["grid_limit_kw"] = 3
    retained = advice(context)
    assert retained["status"] == "retain"
    assert retained["immediate_trial"]["import_limit_conflict"]
    assert "site import limit" in retained["reason"]


def test_solar_replenishment_lost_pv_credit_and_forecast_bounds():
    context = home(.22, *([0] * 16), .05, soc=100)
    assert advice(context)["status"] == "retain"
    solar = context.slots[-1]
    solar.pv_forecast_kw = 4
    result = advice(context)
    assert result["net_benefit"] == pytest.approx(.44 - .10 - .10)
    assert result["windows"][0]["terminal_cost"] == pytest.approx(0)
    solar.pv_forecast_lower_kw = 0
    assert advice(context)["status"] == "retain"
    solar.pv_forecast_lower_kw = 4
    assert advice(context, {**OPTIONS, CONF_BATTERY_WEAR_COST: .20})["status"] == "retain"


def test_duration_efficiency_floor_and_confidence():
    context = home(1, soc=20)
    result = advice(context, {**OPTIONS, CONF_BATTERY_ROUND_TRIP_EFFICIENCY_PERCENT: 81})
    assert sum((datetime.fromisoformat(w["end"]) - datetime.fromisoformat(w["start"])).total_seconds()
               for w in result["windows"]) == 13 * 60
    assert result["windows"][-1]["end_soc_percent"] >= 10
    context.current_battery_soc_percent = 10
    assert advice(context)["status"] == "retain"
    context.current_battery_soc_percent = 100
    context.forecast_confidence = .8
    context.slots[0].baseline_load_forecast_kw = 3
    row = advice(context)["windows"][0]
    assert row["battery_discharge_kw"] == 4
    assert row["net_grid_kw"] == 1
    assert row["uncertainty_cost"] == pytest.approx(.10 / 6)
    assert advice(context)["net_benefit"] == pytest.approx(.5 - .025 - .10 - .10)


def test_unverified_rate_pending_external_and_cooldown():
    context = home(1)
    assert advice(context, {**OPTIONS, CONF_GRID_EXPORT_LIMIT_KW: 3})["status"] == "retain"
    context.export_limit = {"ownership": {"pending": {"sent": True}}}
    assert "confirmation" in advice(context)["reason"]
    context.export_limit = {"feedback_ready": False}
    assert advice(context)["status"] == "withheld"
    context.export_limit = {
        "feedback_ready": True, "feedback": {"watts": 0}, "deferred": True,
        "reason": "export_limit_change_rate_limited",
        "next_eligible_change_at": (NOW + timedelta(minutes=5)).isoformat(),
        "blocks": [{"start": NOW.isoformat(), "end": context.slots[0].end_at.isoformat(), "watts": None}],
    }
    row = advice(context)["windows"][0]
    assert row["start"] == context.export_limit["next_eligible_change_at"]
    assert advice(context)["windows"][-1]["end"] == context.slots[0].end_at.isoformat()
    context.slots[0].pv_forecast_kw = 4
    context.slots[0].pv_forecast_lower_kw = 0
    assert advice(context, {**OPTIONS, CONF_GRID_EXPORT_LIMIT_KW: 5})["status"] == "retain"


def battery_hass(profile_updated=NOW):
    return SimpleNamespace(states={
        "sensor.soc": SimpleNamespace(last_updated=NOW, attributes={"unit_of_measurement": "%"}),
        "select.profile": SimpleNamespace(last_updated=profile_updated, attributes={"control_update_status": "idle"}),
    })


def test_advisory_only_gateway_and_stale_soc(monkeypatch):
    context = home(1)
    hass = battery_hass()
    data = {CONF_BATTERY_SOC: "sensor.soc", CONF_ENPHASE_PROFILE: "select.profile",
            CONF_ENPHASE_EXPORT_LIMIT_ENTITY: "select.limit"}
    manager = InputManager(hass, data, OPTIONS)
    readback = {"watts": 0}
    monkeypatch.setattr(enphase_export_limit, "feedback", lambda *_: (readback, None))
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    assert advice(context)["status"] == "retain"
    readback.update(watts=None, pending=True)
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    assert "pending" in advice(context)["reason"]
    context.battery_export_evidence = InputManager(hass, {}, OPTIONS).battery_export_evidence(NOW)
    assert "stale" in advice(context)["reason"]


def test_invalid_and_conflicting_profiles():
    context = home(1)
    context.current_enphase_profile = "AI"
    assert "read-only" in advice(context)["reason"]
    context.current_enphase_profile = "Backup"
    assert advice(context)["status"] == "withheld"
    context.current_enphase_profile = "Self"
    planner = DryRunPlanner({**OPTIONS, CONF_ENPHASE_CONTROL_ENABLED: True})
    action = planner._enphase_action(context, NOW, context.slots[0].end_at)
    assert "conflicts" in recommendation(context, planner.options, [action])["reason"]
    context.slots[0].export_price = None
    assert advice(context)["status"] == "withheld"
    context.slots[0].export_price = 1
    context.slots[0].pv_forecast_lower_kw = 0
    context.slots[0].pv_forecast_kw = None
    assert advice(context)["status"] == "withheld"


def test_no_commands_or_savings_credit_and_advisory_history():
    context = home(1, 0)
    off = DryRunPlanner({**DEFAULT_OPTIONS, CONF_PLANNER_ENABLED: True}).render_plan(context, [])
    assert "battery_export" not in off.decision_audit
    plan = DryRunPlanner(OPTIONS).render_plan(context, [])
    assert "battery_export_advice" not in json.loads(_build_prompt(context, off))["plan"]
    prompt = json.loads(_build_prompt(context, plan))["plan"]["battery_export_advice"]
    assert prompt["timing"] == "now" and "end_soc_percent" not in prompt
    assert plan.actions == off.actions == []
    assert plan.estimated_daily_cost == off.estimated_daily_cost
    store = PlannerStore.__new__(PlannerStore)
    store.data = _normalize_loaded_data({})
    coordinator = SimpleNamespace(data=plan, entry=SimpleNamespace(entry_id="test"), options=OPTIONS, store=store)
    assert _battery_advice(coordinator)["battery_export"]["window_count"] == 6
    assert calendar_event_records(coordinator, confirmed_only=True) == []
    events = calendar_event_records(coordinator)
    assert "recommendation only" in events[0]["summary"]
    assert "confirmed_start" not in events[0]
    store.record_plan(plan, calendar_events=None)
    restored = _normalize_loaded_data(store.data)
    assert restored["battery_export_history"][0]["status"] == "planned"
    assert not restored["ownership"] and not restored["execution_audit"]


def test_mid_interval_full_battery_only_earns_capped_pv_after_filling():
    context = home(1, .20, soc=90)
    context.slots[1].pv_forecast_kw = 4
    context.slots[1].confirmed_export_cap_kw = 1
    result = advice(context)
    # First 15 min fill the last kWh. Only 1 kW for 15 min can then be sold.
    assert result["baseline_cost"] == pytest.approx(-.05)
    assert sum(w["incremental_revenue"] for w in result["windows"]) == pytest.approx(1.95)


def test_other_charger_and_extension_confidence():
    context = home(1, 0, soc=30)
    context.battery_export_evidence.update(extension_confidence=.8)
    assert advice(context)["windows"][0]["confidence"] == .8
    context.battery_export_evidence.update(other_ev_kw=2, grid_limit_kw=3)
    context.slots[1].projected_ev_load_kw = 2
    assert advice(context)["status"] == "retain"
    context.battery_export_evidence.update(extension_unsafe=True)
    assert "departure" in advice(context)["reason"]


def test_explain_distinguishes_stale_profile_and_soc():
    from custom_components.ha_energy_planner.advice_runtime import _material_plan_fingerprint

    context = home(1)
    data = {CONF_BATTERY_SOC: "sensor.soc", CONF_ENPHASE_PROFILE: "select.profile"}
    hass = battery_hass(NOW - timedelta(minutes=16))
    context.battery_export_evidence = InputManager(hass, data, OPTIONS).battery_export_evidence(NOW)
    planner = DryRunPlanner(OPTIONS)
    plan = planner.render_plan(context, [])
    assert "profile is stale" in json.loads(_build_prompt(context, plan))["plan"]["battery_export_advice"]["reason"]
    context.battery_export_evidence.update(soc_stale=True)
    assert _material_plan_fingerprint(plan) != _material_plan_fingerprint(planner.render_plan(context, []))


@pytest.mark.parametrize("load", ["projected_ev_load_kw", "projected_hvac_load_kw", "other_ev_kw"])
def test_export_cap_is_safe_if_discretionary_load_stops(load):
    context = home(1)
    context.climate_inputs["load_excludes_hvac"] = True
    if load == "other_ev_kw":
        context.battery_export_evidence[load] = 2
    else:
        setattr(context.slots[0], load, 2)
    assert advice(context)["windows"][0]["net_grid_kw"] == 2
    assert advice(context, {**OPTIONS, CONF_GRID_EXPORT_LIMIT_KW: 3})["status"] == "retain"


@pytest.mark.parametrize("stamp", [NOW - timedelta(hours=1), NOW + timedelta(seconds=1), "invalid", None])
def test_cached_soc_report_never_overrides_invalid_device_time(stamp):
    state = SimpleNamespace(last_reported=NOW, attributes={"sampled_at_utc": stamp})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state))
    context = home(1)
    manager = InputManager(hass, {CONF_BATTERY_SOC: "sensor.soc"}, OPTIONS)
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    assert "SOC is stale" in advice(context)["reason"]


def test_disabled_selector_hides_existing_preview_and_unicode_is_bounded():
    plan = DryRunPlanner(OPTIONS).render_plan(home(1), [])
    plan.decision_audit["battery_export"]["windows"][0]["reason"] = "電" * 5000
    coordinator = SimpleNamespace(data=plan, entry=SimpleNamespace(entry_id="電" * 200),
                                  options=OPTIONS, store=SimpleNamespace(data={}))
    event = calendar_event_records(coordinator)[0]
    assert len(event["uid"].encode()) <= 255
    assert len(event["description"].encode()) <= 4096
    coordinator.options = DEFAULT_OPTIONS
    assert not calendar_event_records(coordinator)
    assert not _battery_advice(coordinator)


def test_zero_feed_in_can_unlock_paid_imports_but_negative_protection_still_applies():
    context = home(0, 0, soc=30)
    context.slots[1].projected_ev_load_kw = 4
    context.slots[1].import_price = -.40
    result = advice(context)
    assert result["net_benefit"] == pytest.approx(.80)
    assert result["windows"][0]["gross_revenue"] == 0
    context.slots[0].export_price = -.01
    assert advice(context)["status"] == "retain"


def test_unverified_later_gateway_release_cannot_earn_spike_credit():
    context = home(-.1, -.1, 2)
    context.export_limit = {
        "ready": True, "feedback_ready": True, "feedback": {"watts": 0},
        "blocks": [{"start": slot.valid_at.isoformat(), "end": slot.end_at.isoformat(), "watts": 0}
                   for slot in context.slots[:2]],
    }
    assert advice(context)["status"] == "retain"
    last = context.slots[-1]
    start = last.valid_at + timedelta(minutes=10)
    context.export_limit["blocks"].append({"start": start.isoformat(), "end": last.end_at.isoformat(), "watts": None})
    assert advice(context)["windows"][0]["start"] == start.isoformat()


def test_paid_import_credit_requires_expected_demand_and_confidence():
    context = home(0, 0, soc=30)
    context.forecast_confidence = .75
    later = context.slots[1]
    later.import_price = -.40
    later.baseline_load_forecast_upper_kw = 4
    result = advice(context)
    assert result["immediate_trial"]["net_benefit"] == pytest.approx(-.30 / 6)
    assert result["status"] == "retain" and not result["windows"]
    later.baseline_load_forecast_kw = 3
    result = advice(context)
    assert result["central_net_benefit"] == pytest.approx(.375)
    assert sum(w["uncertainty_cost"] for w in result["windows"]) == pytest.approx(.15)
    assert result["conservative_net_benefit"] == pytest.approx(.60)
    assert result["net_benefit"] == pytest.approx(.375)
    later.baseline_load_forecast_kw = 4
    context.slots[0].baseline_load_forecast_upper_kw = 1
    assert advice(context)["status"] == "planned"


def test_uncertain_paid_imports_do_not_hide_a_later_robust_sale():
    context = home(0, 0, 0, .60, soc=30)
    for slot, price in zip(context.slots, [.8, -.4, .4, .4], strict=True):
        slot.import_price = price
    context.slots[1].baseline_load_forecast_upper_kw = 4
    context.slots[2].pv_forecast_kw = 4
    result = advice(context)
    assert [w["start"] for w in result["windows"]] == [
        (NOW + timedelta(minutes=i)).isoformat() for i in range(90, 120, 5)
    ]
    assert result["net_benefit"] == pytest.approx(.30)


@pytest.mark.parametrize("saved", ["Backup", None, "Self"])
def test_provider_wait_respects_restoration_and_shared_capacity(saved):
    from custom_components.ha_energy_planner.ai_projection import project
    from custom_components.ha_energy_planner.ownership import OwnershipState

    context = home(0, 1)
    context.enphase_full_backup_profile = "Backup"
    context.ev_evidence.update(ai_other_ev_kw=1, ai_grid_limit_kw=3)
    plan, projected = project(
        DryRunPlanner(OPTIONS), context, None, status="ai_waiting", ownership=OwnershipState(enphase_profile=saved),
        active_ends={"battery": context.slots[1].valid_at},
    )
    assert projected.battery_export_evidence["grid_limit_kw"] == 3
    result = plan.decision_audit["battery_export"]
    if saved == "Self":
        assert result["windows"][0]["net_grid_kw"] == 3
    else:
        assert result["status"] == "withheld" and not result["windows"]


def test_failed_projection_never_recommends_unallocated_battery_energy(monkeypatch):
    from custom_components.ha_energy_planner import ai_projection

    def unavailable(*args, **kwargs):
        raise ai_projection.ScheduleError("ai_ev_dwell")

    monkeypatch.setattr(ai_projection, "_project", unavailable)
    plan, _ = ai_projection.project(DryRunPlanner(OPTIONS), home(1), None, status="ai_waiting")
    assert plan.status == "unavailable"
    assert plan.decision_audit["battery_export"]["status"] == "withheld"


def test_paid_imports_cannot_rely_on_another_charger_staying_active():
    context = home(0, 0, soc=30)
    context.battery_export_evidence["other_ev_kw"] = 2
    context.slots[1].import_price = -.40
    result = advice(context)
    assert result["status"] == "retain"
    assert result["immediate_trial"]["net_benefit"] < 0


def test_unverified_future_gateway_cap_does_not_make_recharging_free():
    context = home(.22, 0, .30, soc=100)
    context.slots[-1].pv_forecast_kw = 4
    context.export_limit = {
        "ready": True, "feedback_ready": True, "feedback": {"watts": None},
        "blocks": [{"start": slot.valid_at.isoformat(), "end": slot.end_at.isoformat(), "watts": None}
                   for slot in context.slots[:2]],
    }
    result = advice(context)
    assert result["baseline_cost"] == 0
    assert result["status"] == "retain"
    assert result["immediate_trial"]["possible_displaced_pv_credit"] == pytest.approx(.60 / 6)
    assert result["immediate_trial"]["net_benefit"] == pytest.approx(-.26 / 6)
    context.slots[0].export_price = .50
    result = advice(context)
    assert result["net_benefit"] == pytest.approx(.30)
    assert sum(w["net_benefit"] for w in result["windows"]) == pytest.approx(.30)


@pytest.mark.parametrize("source", ["unmanaged", "waiting_ev", "waiting_hvac"])
def test_unbounded_headroom_is_not_a_commitment_to_paid_imports(source):
    from custom_components.ha_energy_planner.ai_projection import project

    context = home(0, 0, soc=30)
    context.slots[1].import_price = -.4
    context.ev_policy_allowed = False
    planner = DryRunPlanner({**OPTIONS, "ev_charge_rate_kw": 2})
    if source == "unmanaged":
        plan = planner.create_plan(context)
    else:
        if source == "waiting_ev":
            context.ev_charging = True
        else:
            context.current_hvac_power_kw = 2
            context.current_hvac_mode = "cool"
        plan, context = project(planner, context, None, status="ai_waiting")
    slot = context.slots[1]
    assert slot.projected_ev_load_kw + slot.projected_hvac_load_kw == 2
    assert plan.decision_audit["battery_export"]["status"] == "retain"


def test_planned_load_supersedes_only_its_own_reservation():
    context = home(0, 0, soc=30)
    slot = context.slots[1]
    slot.import_price = -.40
    context.climate_inputs["load_excludes_hvac"] = True
    slot.project_load(ev_kw=2, hvac_kw=2, reserve_only=True)
    slot.project_load(ev_kw=2)
    assert slot.expected_ev_kw == 2 and slot.expected_hvac_kw == 0
    slot.project_load(hvac_kw=2)
    assert advice(context)["net_benefit"] == pytest.approx(.80)


def test_charge_now_target_releases_remainder_of_tariff_slot():
    from custom_components.ha_energy_planner.ev_modes import NOW as CHARGE_NOW
    from custom_components.ha_energy_planner.ev_modes import mode_action
    from custom_components.ha_energy_planner.ev_policy import PowerCapability

    context = home(1, soc=90)
    context.ev_charging = False
    context.ev_connected = True
    context.ev_vehicle_id = "vehicle"
    context.ev_target_soc_percent = 80
    context.current_ev_soc_percent = 79
    context.ev_evidence.update(
        green_supported=True, power_capability=PowerCapability("number.amps", "A", 6, 32, 1, 6, .25, 15),
    )
    options = {**OPTIONS, "ev_charge_rate_kw": 4, "ev_soc_per_kwh": 3}
    action = mode_action(context, options, CHARGE_NOW)
    windows = recommendation(context, options, [action])["windows"]
    assert windows[0]["start"] == (NOW + timedelta(minutes=5)).isoformat()
    assert windows[-1]["end"] == context.slots[0].end_at.isoformat()
    assert sum(w["net_grid_kwh"] for w in windows) == pytest.approx(4 * 25 / 60)
    assert context.slots[0].projected_ev_load_kw == 4


def test_delayed_ai_charge_stops_at_target_and_skips_excess_allocation():
    from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction

    context = home(1, .1, soc=90)
    for slot in context.slots:
        slot.projected_ev_load_kw = 4
    rows = [{"interval_start": (slot.valid_at + timedelta(minutes=5)).isoformat(),
             "interval_end": slot.end_at.isoformat(), "energy_kwh": 4 * 25 / 60,
             "added_soc_percent": 1 if index == 0 else 0, "physical_power_kw": 4}
            for index, slot in enumerate(context.slots)]
    action = PlanAction("ev", "home", NOW, context.slots[-1].end_at, ActionAsset.EV, ActionKind.EV_SCHEDULE,
                        {"charging_reason": "ai_schedule", "allocated_slots": rows, "soc_per_kwh": 3}, [], [], None, 1)
    result = recommendation(context, OPTIONS, [action])
    assert [w["start"] for w in result["windows"]] == [
        (NOW + timedelta(minutes=i)).isoformat() for i in (0, 10, 15, 20, 25)
    ]
    assert result["baseline_end_soc_percent"] == pytest.approx(90 - 10 / 3)
    rows[0]["added_soc_percent"] = 5
    full = recommendation(context, OPTIONS, [action])
    assert len(full["windows"]) == 1
    del rows[0]["interval_end"]
    assert recommendation(context, OPTIONS, [action])["status"] == "withheld"


@pytest.mark.parametrize("soc", [None, -1, 101, float("nan")])
def test_missing_or_impossible_soc_withholds_comparison(soc):
    assert advice(home(1, soc=soc))["status"] == "withheld"


@pytest.mark.parametrize("expected", [None, (0, 0), (1, 0)])
def test_climate_upper_load_does_not_create_paid_imports(monkeypatch, expected):
    from custom_components.ha_energy_planner import planner as planner_module

    context = home(0, 0, soc=30)
    context.slots[1].import_price = -.40
    context.climate_inputs["load_excludes_hvac"] = True
    monkeypatch.setattr(planner_module, "baseline_mode", lambda *args: "cool")

    def trajectory(*args, conservative=False, **kwargs):
        if expected is None:
            return None
        return SimpleNamespace(powers_kw=(2, 2) if conservative else expected)

    monkeypatch.setattr(planner_module, "simulate", trajectory)
    DryRunPlanner(OPTIONS).project_existing_climate(context, {})
    assert context.slots[1].projected_hvac_load_kw > 0
    assert context.slots[0].expected_hvac_load_kw == (1 if expected == (1, 0) else 0)
    assert advice(context)["status"] == "retain"


def test_exact_minimum_and_just_below():
    assert advice(home(.30, soc=20))["status"] == "planned"
    assert advice(home(.299999, soc=20))["status"] == "retain"


def test_suspended_auto_does_not_reinstate_current_allocation():
    from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, PlanAction

    context = home(1, 0)
    rows = [{"valid_at": slot.valid_at.isoformat(), "interval_start": slot.valid_at.isoformat(),
             "interval_end": slot.end_at.isoformat(), "energy_kwh": 2} for slot in context.slots]
    action = PlanAction("ev", "home", NOW, context.slots[-1].end_at, ActionAsset.EV, ActionKind.EV_SCHEDULE,
                        {"charging_reason": "ev_vehicle_suspended", "allocated_slots": rows}, [], [], None, 1)
    result = recommendation(context, OPTIONS, [action])
    assert result["timing"] == "now"
    assert result["baseline_end_soc_percent"] == pytest.approx(30)


@pytest.mark.parametrize("waiting", [True, False])
def test_idle_thermostat_demand_protected_without_changing_control(monkeypatch, waiting):
    from custom_components.ha_energy_planner import planner as planner_module
    from custom_components.ha_energy_planner.ai_projection import project

    context = home(.85, 0, soc=30)
    context.slots[1].import_price = 1.1
    context.climate_inputs["load_excludes_hvac"] = True
    context.current_hvac_mode = "heat"
    context.current_hvac_power_kw = 0
    monkeypatch.setattr(planner_module, "baseline_mode", lambda *args: "heat")
    monkeypatch.setattr(planner_module, "simulate", lambda *a, **kw: SimpleNamespace(powers_kw=(0, 4)))
    planner = DryRunPlanner(OPTIONS)
    assert advice(context)["status"] == "planned"
    if waiting:
        plan, context = project(planner, context, None, status="ai_waiting")
    else:
        plan = planner.render_plan(context, [])
    assert context.slots[1].projected_hvac_load_kw == 0
    assert plan.decision_audit["battery_export"]["status"] == "retain"


@pytest.mark.parametrize("provenance", [False, None])
def test_gross_load_cannot_earn_duplicate_hvac_credit(provenance):
    context = home(0, 0, soc=30)
    context.climate_inputs["load_excludes_hvac"] = provenance
    slot = context.slots[1]
    slot.import_price = -.4
    slot.baseline_load_forecast_kw = slot.projected_hvac_load_kw = 2
    result = advice(context)
    assert result["status"] == "withheld"
    assert "already include" in result["reason"]
    assert not result["windows"]


def test_earlier_heating_completion_does_not_erase_later_central_demand(monkeypatch):
    from custom_components.ha_energy_planner import planner as planner_module
    from custom_components.ha_energy_planner.battery_export import _periods

    context = home(.85, 0, 0, soc=35)
    context.climate_inputs["load_excludes_hvac"] = True
    context.slots[1].import_price = context.slots[2].import_price = 1.2

    def trajectory(*args, conservative=False, **kwargs):
        return SimpleNamespace(powers_kw=(0, 3, 0) if conservative else (0, 2, 2))

    monkeypatch.setattr(planner_module, "baseline_mode", lambda *args: "heat")
    monkeypatch.setattr(planner_module, "simulate", trajectory)
    DryRunPlanner(OPTIONS).project_existing_climate(context, {})
    assert [s.projected_hvac_load_kw for s in context.slots] == [0, 3, 0]
    periods = _periods(context, OPTIONS, [])
    assert [p.expected_net_kw for p in periods] == [0] * 6 + [2] * 12
    assert [p.net for p in periods] == [0] * 6 + [3] * 6 + [2] * 6
    assert advice(context)["status"] == "retain"


@pytest.mark.parametrize("excluded", [True, False, None])
def test_learned_household_load_must_exclude_charging(excluded):
    context = home(0, 0, soc=30)
    slot = context.slots[1]
    slot.import_price = -.4
    slot.baseline_load_forecast_kw = slot.projected_ev_load_kw = 2
    hass = battery_hass()
    data = {CONF_BATTERY_SOC: "sensor.soc", CONF_ENPHASE_PROFILE: "select.profile"}
    manager = InputManager(hass, data, OPTIONS, load_forecast_model={"cleaning": {"ev_clean_all_chunks": excluded}})
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    result = advice(context)
    if excluded:
        assert result["net_benefit"] == pytest.approx(.80)
    else:
        assert result["status"] == "withheld"
        assert "planned EV charge" in result["reason"]


def test_partial_history_is_not_proof_of_clean_household_load():
    context = home(0, 0, soc=30)
    context.climate_inputs["load_excludes_hvac"] = True
    context.slots[1].projected_hvac_load_kw = 2
    cleaning = {"ev_intervals_excluded": True, "hvac_power_subtracted": True}
    manager = InputManager(SimpleNamespace(states={}), {}, OPTIONS, load_forecast_model={"cleaning": cleaning})
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    assert context.battery_export_evidence["load_excludes_ev"] is False
    assert "already include" in advice(context)["reason"]


@pytest.mark.parametrize("attributes", [{"unit_of_measurement": "W"}, {}])
def test_unit_only_soc_change_invalidates_advice(attributes):
    state = SimpleNamespace(state="50", last_updated=NOW,
                            attributes={"unit_of_measurement": "%", "control_update_status": "confirmed"})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: state))
    data = {CONF_BATTERY_SOC: "sensor.soc", CONF_ENPHASE_PROFILE: "select.profile"}
    manager = InputManager(hass, data, OPTIONS)
    context = home(1)
    context.battery_export_evidence = manager.battery_export_evidence(NOW)
    assert advice(context)["status"] == "planned"
    state.attributes = {**attributes, "control_update_status": "confirmed"}
    changed = manager.battery_export_evidence(NOW)
    assert changed != context.battery_export_evidence
    context.battery_export_evidence = changed
    assert "percentage" in advice(context)["reason"]
    assert advice(context)["status"] == "withheld"


def test_waiting_for_ai_still_counts_confirmed_charge():
    from custom_components.ha_energy_planner.ai_projection import project

    context = home(1, 0)
    context.ev_charging = True
    context.current_ev_soc_percent = 50
    context.ev_target_soc_percent = 80
    context.ev_evidence["ai_reserved_ev_kw"] = 4
    context.battery_export_evidence["load_excludes_ev"] = False
    plan, projected = project(DryRunPlanner(OPTIONS), context, None, status="ai_waiting",
                              active_ends={"vehicle": context.slots[1].valid_at})
    assert projected.slots[0].expected_ev_load_kw == 4
    assert "planned EV charge" in plan.decision_audit["battery_export"]["reason"]


def test_climate_recovery_changes_sale_to_retention():
    context = home(.8, 0, soc=30)
    context.climate_inputs["load_excludes_hvac"] = True
    context.slots[1].import_price = 1
    assert advice(context)["status"] == "planned"
    context.slots[1].upper_hvac_kw = 4
    assert advice(context)["status"] == "retain"


def test_rejected_auto_charge_cannot_earn_import_credit():
    from custom_components.ha_energy_planner.models import ActionAsset

    context = home(0, 0, soc=30)
    context.slots[1].import_price = -.4
    context.ev_charging = False
    context.ev_connected = True
    context.current_ev_soc_percent = 70
    context.ev_target_soc_percent = 80
    context.forecast_confidence_by_source["pv_forecast_entity"] = .8
    plan = DryRunPlanner({**OPTIONS, "minimum_solar_confidence": 95}).create_plan(context)
    assert all(action.asset != ActionAsset.EV for action in plan.actions)
    assert context.slots[1].projected_ev_load_kw > 0
    assert context.slots[1].expected_ev_load_kw == 0
    assert plan.decision_audit["battery_export"]["status"] == "retain"


def test_keep_on_at_target_cannot_create_fictitious_paid_imports():
    context = home(-.1, 0, 0, soc=60)
    context.ev_connected = True
    context.ev_charging = False
    context.current_ev_soc_percent = context.ev_target_soc_percent = 80
    context.slots[-1].import_price = -.4
    context.slots[-1].baseline_load_forecast_kw = 4
    planner = DryRunPlanner({**OPTIONS, "ev_keep_charger_on": True, "ev_charge_rate_kw": 4})
    plan = planner.create_plan(context)
    assert any(action.desired_state.get("keep_charger_on") for action in plan.actions)
    assert context.slots[0].projected_ev_load_kw == 4
    assert context.slots[0].expected_ev_load_kw == 0
    assert plan.decision_audit["battery_export"]["status"] == "retain"


def test_replay_same_label_profile_and_cached_soc():
    fixture = Path(__file__).parent / "fixtures/battery_export/enphase_reports.json"
    rows = json.loads(fixture.read_text())
    now = datetime.fromisoformat(rows["reported_at"])
    data = {CONF_BATTERY_SOC: "sensor.soc", CONF_ENPHASE_PROFILE: "select.profile"}
    states = {key: SimpleNamespace(last_reported=now, last_updated=now, **rows[key]) for key in data.values()}
    context = home(1)
    context.current_enphase_profile = context.enphase_self_consumption_profile = states["select.profile"].state

    def replay():
        manager = InputManager(SimpleNamespace(states=states), data, OPTIONS)
        context.battery_export_evidence = manager.battery_export_evidence(now)
        return advice(context)

    assert "settled" in replay()["reason"]
    for entity, key, value, expected in rows["changes"]:
        states[entity].attributes[key] = value
        assert replay()["status"] == expected
    del states["select.profile"].attributes["control_update_status"]
    states["sensor.soc"].attributes["unit_of_measurement"] = "%"
    assert "settled" in replay()["reason"]

    states["select.profile"].attributes["control_update_status"] = "idle"
    states["sensor.soc"].attributes["sampled_at_utc"] = rows["future_sample"]
    assert "SOC is stale" in replay()["reason"]
    now = datetime.fromisoformat(rows["future_sample"]) + timedelta(minutes=1)
    states["select.profile"].last_reported = now
    states["sensor.soc"].last_reported = now
    assert "SOC is stale" in replay()["reason"]
    states["sensor.soc"].last_updated = now
    assert replay()["status"] == "planned"


def test_local_dry_mode_reserves_current_power_without_changing_control():
    context = home(1)
    context.climate_inputs["load_excludes_hvac"] = True
    context.current_hvac_mode = "dry"
    context.current_hvac_power_kw = 4
    plan = DryRunPlanner(OPTIONS).render_plan(context, [])
    assert plan.decision_audit["battery_export"]["status"] == "retain"
    assert context.slots[0].projected_hvac_load_kw == 0


@pytest.mark.parametrize("elapsed", [0, 10, 270])
def test_discharge_values_exact_remaining_duration(elapsed):
    context = home(1)
    context.created_at = NOW + timedelta(seconds=elapsed)
    context.slots[0].valid_at = context.created_at
    context.slots[0].end_at = NOW + timedelta(minutes=5)
    if elapsed:
        context.battery_export_evidence["active_discharge_end"] = context.slots[0].end_at
    result = advice(context, {**OPTIONS, "battery_discharge_enabled": True})
    assert result["discharge"]["end"] == context.slots[0].end_at.isoformat()
    assert result["discharge"]["net_benefit"] == pytest.approx(.75 * 4 * (300 - elapsed) / 3600)
    assert result["status"] == ("retain" if elapsed == 270 else "planned")


@pytest.mark.parametrize("price,diverges", [(1, False), (.05, False), (1, True)])
def test_forecast_reuse_matches_independent_balances(monkeypatch, price, diverges):
    from custom_components.ha_energy_planner.battery_export import Model

    context = home(price, 0)
    context.battery_export_evidence["active_discharge_end"] = NOW + timedelta(seconds=90)
    if diverges:
        context.slots[-1].baseline_load_forecast_upper_kw = 2
    options = {**OPTIONS, "battery_discharge_enabled": True}
    advance, optimise = Model.advance, Model.optimise
    calls = 0

    def counted(*args):
        nonlocal calls
        calls += 1
        return advance(*args)

    def independent(self, periods, expected, initial, remaining):
        assert (periods is expected) == (not diverges)
        return optimise(self, periods, list(expected), initial, remaining)

    monkeypatch.setattr(Model, "advance", counted)
    result = advice(context, options)
    shared_calls, calls = calls, 0
    monkeypatch.setattr(Model, "optimise", independent)
    assert result == advice(context, options)
    assert shared_calls > 0
    assert calls == shared_calls * (1 if diverges else 2)


def test_export_advice_uses_only_continuous_forecast_before_gap():
    context = home(1, .1, 5)
    context.slots.pop(1)
    result = advice(context)
    assert result["coverage_hours"] == pytest.approx(.5)
    assert result["coverage_shortfall_hours"] == pytest.approx(23.5)
    assert result["windows"][-1]["end"] == context.slots[0].end_at.isoformat()
    context.local_timezone = "UTC"
    context.ev_ready_by = "16:15"
    context.ev_target_soc_percent = 80
    assert "departure" in advice(context)["reason"]
    context.current_ev_soc_percent = 80
    assert advice(context)["status"] == "planned"
