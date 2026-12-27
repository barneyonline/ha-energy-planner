"""Evidence available from Energy Manager without additional vendor writes."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from custom_components.ha_energy_planner.battery_observation import _delivery, readiness
from custom_components.ha_energy_planner.battery_policy import POWER, SWITCH
from custom_components.ha_energy_planner.const import (
    CONF_BATTERY_CHARGE,
    CONF_BATTERY_DISCHARGE,
    CONF_BATTERY_MAX_CHARGE_KW,
    CONF_BATTERY_PRESERVE,
    CONF_BATTERY_SOC,
    CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED,
    CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    DEFAULT_OPTIONS,
)

NOW = datetime(2026, 11, 1, tzinfo=UTC)


def when(seconds):
    return NOW + timedelta(seconds=seconds)


def state(value, **attrs):
    return NS(state=str(value), attributes=attrs, last_reported=NOW)


def watts(value, offset=0, **attrs):
    return state(value, sampled_at_utc=when(offset).isoformat(), unit_of_measurement="W", **attrs)


@pytest.fixture
def site():
    states = {
        "charge_from_grid": state("on"),
        "grid_mode": state("on_grid"), "storm_alert": state("inactive"), "battery_overall_status": state("normal"),
        "battery_reserve": state(20), "battery_shutdown_level": state(10),
        "site_battery_power": watts(-3000), "site_grid_power": watts(4200),
        "current_production_power": watts(0), "soc": state(50, live_status_received_at_utc=NOW.isoformat()),
        **{key: state("off") for key in SWITCH.values()},
        **{key: watts(0, -300, last_window_seconds=303) for key in POWER.values()},
    }
    options = {**DEFAULT_OPTIONS, CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED: True, CONF_BATTERY_CHARGE: True,
               CONF_ENPHASE_BATTERY_EXPORT_CONTROL_ENABLED: True, CONF_BATTERY_DISCHARGE: True,
               CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True, CONF_BATTERY_PRESERVE: True}
    coord = NS(charge_from_grid_force_schedule_available=True,
               vpp_runtime=NS(enabled=False, enrollment_state="unenrolled"))
    hass = NS(services=NS(has_service=lambda *_: True), states=NS(get=states.get))
    owner = NS(hass=hass, options=options, entry_data={CONF_BATTERY_SOC: "soc"})
    return NS(states=states, coord=coord, owner=owner,
              check=lambda **kwargs: readiness(owner, dict(states=states, coord=coord), NOW, **kwargs))


def test_counter_windows_and_profile_lock(site):
    assert site.check()["schedule_ready"] == ["cfg", "dtg", "rbd"]
    site.states[SWITCH["cfg"]].attributes["read_only"] = True
    assert "cfg" in site.check()["blockers"]
    assert "cfg" in site.check(profile_locked=True)["schedule_ready"]
    site.states.pop("current_production_power")
    site.states[POWER["cfg"]] = watts(0, last_window_seconds=600)
    site.states[POWER["rbd"]] = watts(-5, last_window_seconds=303)
    site.states[POWER["dtg"]].attributes.update(unit_of_measurement="kW")
    site.states[POWER["dtg"]].state = "2"
    info = site.check(profile_locked=True)
    assert info["schedule_ready"] == ["dtg"]
    assert info["readings"]["dtg"] == (2000, when(-603), when(-300))
    assert set(info["blockers"]) == {"cfg", "rbd"}


def test_reported_limits(site):
    site.coord.battery_status_summary = {"site_max_capacity_kwh": 10, "site_max_power_kw": 5}
    site.owner.options[CONF_BATTERY_MAX_CHARGE_KW] = 6
    assert site.check()["schedule_ready"] == ["dtg", "rbd"]
    site.coord.battery_status_summary["site_max_capacity_kwh"] = 9
    with pytest.raises(ValueError, match="exceeds"):
        site.check()
    site.coord.battery_status_summary = {}
    site.owner.options[CONF_BATTERY_MAX_CHARGE_KW] = 0
    with pytest.raises(ValueError, match="Invalid configured"):
        site.check()


@pytest.mark.parametrize(("key", "value"), [
    ("grid_mode", state("off_grid")), ("battery_shutdown_level", state(-1)), ("soc", state(12)),
    ("soc", state("NaN")), ("storm_alert", state("inactive", critical_alert_override=True)),
    ("soc", state(50, sampled_at_utc=when(-190).isoformat())),
    ("site_battery_power", watts(-3000, using_cached=True)),
])
def test_protection(site, key, value):
    site.states[key] = value
    with pytest.raises(ValueError):
        site.check()


def test_vpp_and_services(site):
    event = NS(actionable=lambda _: True, start=when(100))
    site.coord.vpp_runtime = NS(enabled=True, enrollment_state="enrolled", available=True,
                                snapshot=NS(truncated=False), events=[event])
    with pytest.raises(ValueError, match="Grid services"):
        site.check()
    site.coord.vpp_runtime.events.clear()
    assert site.check()["schedule_ready"]
    site.owner.hass.services.has_service = lambda *_: False
    with pytest.raises(ValueError, match="services unavailable"):
        site.check()


def operation(kind):
    return {"operation": {"schedule_type": kind, "initial_soc": 50, "start": NOW.isoformat(),
                          "end": when(900).isoformat(), "expected_kw": 4, "expected_full_kw": 5, "demand_kw": 2}}


@pytest.mark.parametrize(("kind", "grid", "battery", "soc"), [
    ("cfg", 4200, -3000, 52), ("dtg", -2200, 3000, 48), ("rbd", 3000, 0, 50),
])
def test_aggregate_only_bridges_latency(kind, grid, battery, soc):
    saved = operation(kind)
    info = {"grid": grid, "battery": battery, "solar": 0, "soc": soc,
            "grid_at": when(300), "battery_at": when(300), "solar_at": when(300), "soc_at": when(300),
            "readings": {kind: (0, when(-3), when(300))}}
    assert _delivery(saved, info, when(301)) == saved
    assert _delivery(saved, info, when(900))["delivery_failed"]
    assert _delivery(saved, {**info, "solar_at": NOW}, when(301))["delivery_failed"]
    assert _delivery(saved, {**info, "solar": -1}, when(301))["delivery_failed"]
    info["readings"][kind] = (0 if kind == "rbd" else 2000, when(300), when(603))
    result = _delivery(saved, info, when(603))
    assert result["incomplete"] and result["observed_start"] == when(300).isoformat()
    if kind != "rbd":
        assert result["observed_power_kw"] == 3


def test_missed_intervals_and_weak_samples():
    saved = operation("cfg")
    info = {"soc": 52, "soc_at": when(60), "readings": {"cfg": (4000, NOW, when(60))}}
    result = _delivery(saved, info, when(60))
    assert result["status"] == "importing" and "incomplete" not in result
    info["readings"]["cfg"] = (1, when(60), when(120))
    assert _delivery(result, info, when(120)) == result
    info["readings"]["cfg"] = (4000, when(280), when(340))
    assert _delivery(result, info, when(340))["delivery_failed"]
    assert _delivery(saved, {"readings": {}}, when(60)) == saved


@pytest.mark.parametrize("kind", ["cfg", "dtg"])
def test_reduced_power_prices_owned_and_competing_schedules(kind):
    from custom_components.ha_energy_planner.battery_export import Model, Period
    from custom_components.ha_energy_planner.battery_optimisation import _metered_periods, optimise

    battery = dict(capacity_kwh=10., max_charge_kw=6., max_discharge_kw=6., round_trip_efficiency=1.,
                   reserve_soc_percent=10.)
    model = Model(battery, 1., 1., 6., 0., 0., 1., 10.)
    period = Period(NOW, 1/6, 0., -1., 1., 10., True, True, 0., 0.)
    operation = dict(schedule_type=kind, start=when(-60).isoformat(), end=when(600).isoformat(),
                     observed_power_kw=3., limit=60 if kind == "cfg" else 40)
    advice = optimise(model, [period], 5., {kind}, operation)
    assert advice["incumbent_gain"] == pytest.approx(.5)
    assert advice["net_benefit"] == pytest.approx(.5)
    assert advice["windows"][0]["expected_direction_kw"] == 3.
    assert advice["windows"][0]["target_soc_percent"] == operation["limit"]
    # A return to nameplate power must never breach a site limit.
    model.import_limit = 4.
    from dataclasses import replace

    limited = replace(period, cap=4.)
    assert optimise(model, [limited], 5., {kind}, operation)["status"] == "retain"
    later = replace(period, start=when(600))
    periods = [period, later]
    assert _metered_periods(model, periods, {}) == periods
    assert _metered_periods(model, periods, dict(operation, observed_power_kw=8.)) == periods
    first, second, third = _metered_periods(model, periods, dict(operation, end=when(300).isoformat()))
    assert first.hours == second.hours == 1/12 and second.start == when(300)
    assert third == later and not second.observed_charge_kw and not second.observed_discharge_kw


def test_missing_switch_and_locked_support(site):
    site.coord.charge_from_grid_force_schedule_available = False
    site.states.pop(SWITCH["dtg"])
    assert site.check()["schedule_ready"] == ["rbd"]
    assert site.check(profile_locked=True)["schedule_ready"] == ["cfg", "rbd"]
    for key in POWER.values():
        site.states[key] = watts(0, last_window_seconds=60)
    assert site.check()["verification"] == "directional"


def test_reprice_invalid_incumbent_and_long_window():
    from custom_components.ha_energy_planner.battery_export import Model, Period
    from custom_components.ha_energy_planner.battery_optimisation import optimise

    battery = dict(capacity_kwh=10., max_charge_kw=6., max_discharge_kw=6., round_trip_efficiency=1.,
                   reserve_soc_percent=0.)
    model = Model(battery, 1., 0., 6., 0., 0., 1., 10.)
    periods = [Period(when(60*i), 1/60, 0., -1., 1., 10., True, True, 0., 0.) for i in range(13)]
    assert optimise(model, periods[:1], 0., {"cfg"}, {})["status"] == "retain"
    op = dict(schedule_type="cfg", start=NOW.isoformat(), end=when(600).isoformat())
    for limit in (50, 102):
        advice = optimise(model, periods, 5., {"cfg"}, dict(op, limit=limit))
        assert advice["incumbent_gain"] == 0
        assert len(advice["windows"][0]["intervals"]) == 12


def test_mapped_ev_and_gateway_boundaries():
    from custom_components.ha_energy_planner.battery_export import recommendation
    from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot, InputHealth, OccupancyState

    slots = [DecisionSlot(NOW, -.5, 0, 0, 0, end_at=when(300), expected_ev_until=when(120))]
    context = DecisionContext(NOW, "home", slots, 20, None, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
                              battery_export_evidence={"load_excludes_ev": True, "load_excludes_hvac": True},
                              current_enphase_profile="Self", enphase_self_consumption_profile="Self",
                              ev_ready_by="00:04", ev_target_soc_percent=80, local_timezone="UTC")
    options = {**DEFAULT_OPTIONS, CONF_ENPHASE_BATTERY_IMPORT_CONTROL_ENABLED: True}
    assert recommendation(context, options, [])["coverage_hours"] == pytest.approx(1/12)
    context.export_limit["reason"] = "export_tariff_ambiguous_duration"
    assert "Gateway protection" in recommendation(context, options, [])["reason"]
