"""Economic climate regression tests using deterministic measurements and tariffs."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from ai_schedule_test_helpers import request_snapshot

from custom_components.ha_energy_planner import climate_optimizer
from custom_components.ha_energy_planner.climate_economics import site_cost
from custom_components.ha_energy_planner.climate_inputs import (
    climate_identity,
    finite,
    instant,
    read_climate_inputs,
    validate_climate_config,
)
from custom_components.ha_energy_planner.climate_learning import (
    cop_at,
    electrical_power,
    fit_humidity,
    fit_physical,
    fit_rooms,
    neighbours,
    observe,
    quantile,
    rebind_climate_timing_identity,
    ridge,
    temperature_step,
    train_climate,
    validate,
)
from custom_components.ha_energy_planner.climate_models import ClimateSetting, ClimateTrajectory, SiteCost
from custom_components.ha_energy_planner.climate_optimizer import comfort_valid, optimise, revalidate_schedule, simulate
from custom_components.ha_energy_planner.climate_runtime import economic_actions, update_readiness
from custom_components.ha_energy_planner.const import CONF_BATTERY_USABLE_CAPACITY_KWH, DEFAULT_OPTIONS
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
    Override,
)

NOW = datetime(2026, 9, 13, 12, tzinfo=UTC)


def context(count=6):
    return DecisionContext(
        NOW,
        "economic-test",
        [
            DecisionSlot(NOW + timedelta(minutes=5 * i), 0.5, 0.1, 0.0, 0.0, outdoor_temperature_forecast_c=10)
            for i in range(count)
        ],
        None,
        None,
        OccupancyState.OCCUPIED,
        InputHealth.HEALTHY,
        current_hvac_mode="heat",
        current_hvac_temperature_c=21.0,
        current_hvac_power_kw=1.0,
        current_outdoor_temperature_c=10,
        occupied_temperature_low_c=20,
        occupied_temperature_high_c=24,
        climate_inputs={
            "identity": "id",
            "power_source_type": "measured",
            "target": 21.0,
            "load_excludes_hvac": True,
            "currency": "AUD",
            "configuration_valid": True,
        },
    )


def row(at=NOW, **values):
    return {
        "at": at.isoformat(),
        "temperature": 21.0,
        "outdoor": 10.0,
        "power_kw": 1.0,
        "mode": "heat",
        "occupied": "occupied",
        "low": 20.0,
        "high": 24.0,
        "target": 21.0,
        "provenance": "normal",
        "power_source_type": "measured",
        **values,
    }


def test_site_cost_requires_usable_battery_capacity_when_soc_is_known():
    ctx = context(2)
    ctx.current_battery_soc_percent = 50
    assert site_cost(ctx, (1, 1), {**DEFAULT_OPTIONS, CONF_BATTERY_USABLE_CAPACITY_KWH: 0}) is None


@pytest.mark.parametrize("case", ["accepted", "unsupported_target", "unmodeled_slot", "missing_tariff", "no_saving"])
def test_fixed_window_admission_from_standby_checks_evidence_and_savings(monkeypatch, case):
    ctx = context(2)
    ctx.current_hvac_mode = "off"
    model = {"validation": {"heat": {"blockers": [], "energy_error": 0}}}
    if case == "missing_tariff":
        ctx.slots[0].import_price = None
    baseline = ClimateTrajectory((21, 21), (5, 5))
    candidate = ClimateTrajectory((21, 21), (4, 4) if case == "no_saving" else (1, 1))
    modes = []

    def simulate_window(*_, mode, fixed_windows=None, conservative=False, **_kwargs):
        modes.append(mode)
        if not fixed_windows:
            return baseline
        if case == "unmodeled_slot" and conservative:
            return None
        return candidate

    monkeypatch.setattr(climate_optimizer, "simulate", simulate_window)
    requested = 21.25 if case == "unsupported_target" else 21
    window = {0: ClimateSetting("heat", 21, requested_target=requested)}
    result = climate_optimizer.revalidate_fixed_windows(ctx, DEFAULT_OPTIONS, model, window)
    if case == "accepted":
        assert result == (replace(candidate, upper_powers_kw=candidate.powers_kw), baseline, pytest.approx(1 / 3))
    else:
        assert result is None
    assert modes == ([] if case == "unsupported_target" else ["heat"] * 4)


def physical_rows(mode="heat", days=2):
    rows = []
    for day in range(days):
        temp = 21.0
        for i in range(48):
            power = 0.5 + (i % 4) * 0.4 if mode != "off" else 0
            outdoor = 10 + i % 3 if mode != "cool" else 30 + i % 3
            at = NOW - timedelta(days=days - day) + timedelta(minutes=i * 5)
            rows.append(
                row(
                    at,
                    temperature=temp,
                    outdoor=outdoor,
                    power_kw=power,
                    mode=mode,
                    humidity=50.0,
                    irradiance=float(i % 4) * 100,
                )
            )
            temp += (0.1 * (outdoor - temp) + (2 if mode != "cool" else -2) * power) / 12
    return rows


def ready_model():
    return {
        "identity": "id",
        "power_source_type": "measured",
        "baseline_version": 1,
        "validation_version": 1,
        "physical": {"version": 1},
        "trained_at": NOW.isoformat(),
        "validation": {
            mode: {"blockers": [], "temperature_p90": 0, "energy_error": 0, "last_window_at": NOW.isoformat()}
            for mode in ("heat", "cool")
        },
    }


@pytest.mark.parametrize("value", [None, True, False, "nan", float("inf"), object()])
def test_nonfinite_inputs_are_not_numbers(value):
    assert finite(value) is None


def test_absolute_times_and_identity():
    assert finite("2.5") == 2.5
    assert instant("invalid") is None
    assert instant("2026-01-01") is None
    assert instant(NOW) == NOW
    assert climate_identity({}, {}) == climate_identity({}, {})
    assert climate_identity({"daikin_climate_entity": "climate.a"}, {}) != climate_identity({}, {})


@pytest.mark.parametrize(
    "data",
    [
        {"hvac_maximum_humidity": 0},
        {"hvac_maximum_humidity": True},
        {"hvac_cop_table": []},
        {"hvac_cop_table": {"dry": []}},
        {"hvac_cop_table": {"heat": []}},
        {"hvac_cop_table": {"heat": [{}, {}]}},
        {"hvac_cop_table": {"heat": [{"temperature": 10, "cop": 2}, {"temperature": 0, "cop": 3}]}},
        {"hvac_zone_mappings": []},
        {"hvac_zone_mappings": {"climate.a": {}}},
        {"climate_zone_entities": ["climate.a"], "hvac_zone_mappings": {"climate.a": {"temperature": "switch.a"}}},
        {"climate_zone_entities": ["climate.a"], "hvac_zone_mappings": {"climate.a": {"maximum_humidity": 101}}},
    ],
)
def test_optional_configuration_rejects_invalid_contracts(data):
    assert validate_climate_config(data)


def test_optional_configuration_valid():
    assert not validate_climate_config(
        {
            "climate_zone_entities": "climate.a",
            "hvac_zone_mappings": {"climate.a": {"temperature": "sensor.a", "maximum_humidity": 60}},
            "hvac_cop_table": {"heat": [{"temperature": 0, "cop": 2}, {"temperature": 10, "cop": 3}]},
        }
    )


def test_read_optional_inputs_and_units():
    states = {
        "climate.main": SimpleNamespace(attributes={"temperature": 22, "target_temp_step": 1}, state="heat"),
        "sensor.rh": SimpleNamespace(state="50", attributes={"unit_of_measurement": "%"}, last_updated=NOW),
        "sensor.temp": SimpleNamespace(state="68", attributes={"unit_of_measurement": "°F"}, last_updated=NOW),
        "sensor.sun": SimpleNamespace(state="200", attributes={"unit_of_measurement": "W/m²"}, last_updated=NOW),
        "sensor.arrival": SimpleNamespace(state=(NOW + timedelta(hours=1)).isoformat(), attributes={}),
        "sensor.price": SimpleNamespace(state="0.5", attributes={"unit_of_measurement": "AUD/kWh"}),
        "sensor.forecast": SimpleNamespace(
            state="1",
            attributes={
                "issued_at": NOW.isoformat(),
                "forecast": [
                    None,
                    {"valid_at": NOW.isoformat(), "irradiance": 300},
                    {"valid_at": "bad", "irradiance": 2},
                ],
            },
        ),
    }
    data = {
        "daikin_climate_entity": "climate.main",
        "hvac_humidity_entity": "sensor.rh",
        "hvac_irradiance_entity": "sensor.sun",
        "hvac_irradiance_forecast_entity": "sensor.forecast",
        "hvac_arrival_entity": "sensor.arrival",
        "amber_import_price_entity": "sensor.price",
        "climate_zone_entities": ["climate.main"],
        "hvac_zone_mappings": {"climate.main": {"temperature": "sensor.temp"}},
    }
    result = read_climate_inputs(
        SimpleNamespace(states=SimpleNamespace(get=states.get)),
        data,
        DEFAULT_OPTIONS,
        NOW,
        NOW + timedelta(hours=2),
        {"hvac_power_subtracted": True},
    )
    assert result["zones"]["climate.main"]["temperature"] == 20
    assert result["humidity"] == 50
    assert result["irradiance"] == 200
    assert result["arrival"] == states["sensor.arrival"].state
    assert len(result["irradiance_forecast"]) == 1
    assert result["load_excludes_hvac"]
    states["sensor.rh"].last_updated = NOW - timedelta(days=1)
    states["sensor.arrival"].state = NOW.isoformat()
    result = read_climate_inputs(
        SimpleNamespace(states=SimpleNamespace(get=states.get)),
        data,
        DEFAULT_OPTIONS,
        NOW,
        NOW + timedelta(hours=2),
        {},
    )
    assert result["humidity"] is None and result["arrival"] is None


def test_observations_tag_ownership_manual_and_washout():
    ctx = context()
    state = observe({}, ctx, 20)
    assert state["observations"][-1]["provenance"] == "normal"
    assert len(observe(state, ctx, 20)["observations"]) == 1
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control = {"phase": "preconditioning"}
    state = observe(state, ctx, 20)
    assert state["observations"][-1]["provenance"] == "planner"
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control = {}
    state = observe(state, ctx, 20)
    assert state["observations"][-1]["provenance"] == "washout"
    ctx.created_at += timedelta(minutes=25)
    ctx.active_overrides = [Override("manual_hvac", "user", None, "manual")]
    state = observe(state, ctx, 20)
    assert state["observations"][-1]["provenance"] == "manual"
    ctx.climate_inputs["identity"] = "changed"
    assert len(observe(state, ctx, 20)["observations"]) == 1
    ctx.current_hvac_power_kw = None
    assert observe({}, ctx, 20)["observations"] == []


@pytest.mark.parametrize("has_model", [False, True])
def test_climate_refresh_preserves_learning_when_deterministic_timing_changes(has_model):
    before = {**DEFAULT_OPTIONS, "decision_source": "ai", "hvac_precondition_lead_minutes": 120}
    after = {**before, "hvac_precondition_lead_minutes": 150}
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: None))
    older = climate_identity({}, before, include_deterministic_timing=True)
    initial = read_climate_inputs(hass, {}, before, NOW, NOW + timedelta(hours=1), {})["identity"]
    changed = read_climate_inputs(hass, {}, after, NOW, NOW + timedelta(hours=1), {})["identity"]
    assert older != initial == changed

    ctx = context()
    ctx.climate_inputs["identity"] = older
    saved = observe({}, ctx, 20)
    if has_model:
        saved["model"] = {"identity": older, "validation": {"ready": True}}
    ctx.climate_inputs["identity"] = changed
    rebound = rebind_climate_timing_identity(saved, initial, older)
    retained = observe(rebound, ctx, 20)
    assert retained["identity"] == changed
    assert retained["observations"] == saved["observations"]
    if has_model:
        assert retained["model"] == {"identity": changed, "validation": {"ready": True}}
    assert rebind_climate_timing_identity(saved, initial, "different mapping") is saved


def test_neighbours_exclude_future_interventions_and_incompatible_conditions():
    earlier = [row(NOW - timedelta(days=7 * day)) for day in range(1, 7)]
    prediction = neighbours(earlier, row(), "UTC")
    assert prediction and prediction.power_kw == pytest.approx(1)
    assert prediction.active_fraction == 1
    assert neighbours([row()], row(), "UTC") is None
    assert neighbours(earlier, row(at=datetime(2026, 9, 13)), "UTC") is None
    for key, value in [
        ("provenance", "planner"),
        ("occupied", "away"),
        ("mode", "cool"),
        ("outdoor", 40),
        ("temperature", 40),
        ("at", "invalid"),
    ]:
        assert neighbours([{**item, key: value} for item in earlier], row(), "UTC") is None
    off = [{**item, "mode": "off", "power_kw": 0, "target": None} for item in earlier]
    assert neighbours(off, row(mode="off"), "UTC").power_kw == 0


def test_physical_model_solver_and_supported_predictions():
    coefficients = ridge([[1, 0], [0, 1], [1, 1]], [2, 3, 5])
    assert coefficients == pytest.approx([2, 3], abs=0.02)
    assert ridge([], []) is None
    assert quantile([], 0.9) == 0
    for mode in ("heat", "cool", "off"):
        rows = physical_rows(mode)
        fitted = fit_physical(rows)
        assert mode in fitted
        sample = rows[-1]
        assert temperature_step(fitted, sample, 1 / 12) is not None
        assert temperature_step(fitted, {**sample, "outdoor": 100}, 1 / 12) is None
    assert fit_physical([]) == {"version": 1}


def test_humidity_rooms_and_cop_calibration():
    rows = physical_rows()
    assert fit_humidity(rows)["ready"]
    assert fit_humidity([]) == {}
    for item in rows:
        item["zones"] = {"climate.room": {"temperature": item["temperature"], "humidity": 50}}
    assert "heat" in fit_rooms(rows)["climate.room"]["physical"]
    table = [{"temperature": 0, "cop": 2}, {"temperature": 20, "cop": 4}]
    assert cop_at(table, 10) == 3
    assert cop_at(table, -1) is None
    assert electrical_power(rows, "heat", 10, table) > 0
    assert electrical_power([], "heat", 10, []) is None


def test_insufficient_validation_never_qualifies():
    result = validate([], "heat", "UTC", 30)
    assert "history_days" in result.blockers and "active_recall" in result.blockers
    trained = train_climate({"identity": "id", "observations": []}, "UTC", 30, NOW)
    assert trained["identity"] == "id"
    assert trained["validation"]["cool"]["blockers"]


def test_site_energy_counts_exports_and_negative_prices():
    ctx = context(2)
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS).cost == pytest.approx(1 / 12)
    ctx.slots[0].pv_forecast_kw = 2
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS).export_kwh == pytest.approx(1 / 12)
    ctx.slots[1].import_price = -0.5
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS).cost < 0
    ctx.climate_inputs["load_excludes_hvac"] = False
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS) is None


def test_battery_soc_reserve_loss_and_opaque_profile():
    ctx = context(2)
    ctx.current_battery_soc_percent = 50
    ctx.current_enphase_profile = "opaque"
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS) is None
    ctx.current_enphase_profile = ctx.enphase_self_consumption_profile = "self"
    result = site_cost(ctx, (1, 1), DEFAULT_OPTIONS)
    assert result.import_kwh == 0
    assert result.terminal_battery_kwh < 5 - 1 / 6
    ctx.current_battery_soc_percent = 10
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS).import_kwh == pytest.approx(1 / 6)
    ctx.slots[0].pv_forecast_kw = 5
    assert site_cost(ctx, (0, 0), DEFAULT_OPTIONS).terminal_battery_kwh > 1


@pytest.mark.parametrize("change", ["missing", "negative", "gap", "length"])
def test_site_rejects_incomplete_inputs(change):
    ctx = context(2)
    powers = (1, 1)
    if change == "missing":
        ctx.slots[0].import_price = None
    if change == "negative":
        ctx.slots[0].pv_forecast_kw = -1
    if change == "gap":
        ctx.slots[1].valid_at += timedelta(minutes=5)
    if change == "length":
        powers = (1,)
    assert site_cost(ctx, powers, DEFAULT_OPTIONS) is None


def test_readiness_requires_two_daily_passes_and_degrades():
    ctx = context()
    model = ready_model()
    state = update_readiness({}, model, ctx, DEFAULT_OPTIONS)
    assert state["status"] == "learning"
    assert update_readiness(state, model, ctx, DEFAULT_OPTIONS)["status"] == "learning"
    ctx.created_at += timedelta(days=1)
    model["trained_at"] = ctx.created_at.isoformat()
    state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
    assert state["status"] == "active" and state["ever_active"]
    assert (
        update_readiness(state, model, ctx, {**DEFAULT_OPTIONS, "hvac_decision_policy": "observe"})["status"]
        == "ready_observing"
    )
    assert (
        update_readiness(state, model, ctx, {**DEFAULT_OPTIONS, "hvac_decision_policy": "legacy"})["status"]
        == "disabled"
    )
    ctx.current_hvac_power_kw = None
    assert update_readiness(state, model, ctx, DEFAULT_OPTIONS)["status"] == "degraded"
    ctx.created_at += timedelta(days=15)
    assert update_readiness(state, model, ctx, DEFAULT_OPTIONS)["status"] == "degraded"


def test_hard_comfort_boundaries_and_arrival():
    ctx = context(2)
    baseline = ClimateTrajectory((21, 21), (1, 1))
    assert comfort_valid(ctx, baseline, baseline, DEFAULT_OPTIONS)
    assert not comfort_valid(ctx, ClimateTrajectory((21, 25), (1, 1)), baseline, DEFAULT_OPTIONS)
    ctx.occupancy_state = OccupancyState.AWAY
    assert comfort_valid(ctx, ClimateTrajectory((19, 19), (0, 0)), baseline, DEFAULT_OPTIONS)
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=10)).isoformat()
    assert not comfort_valid(ctx, ClimateTrajectory((19, 19), (0, 0)), baseline, DEFAULT_OPTIONS)
    ctx.current_hvac_temperature_c = 19
    assert not comfort_valid(ctx, ClimateTrajectory((18, 19), (0, 0)), baseline, DEFAULT_OPTIONS)


def test_optimizer_fails_closed_without_models_or_load_provenance():
    ctx = context()
    result, diagnostics = optimise(ctx, DEFAULT_OPTIONS, {})
    assert result is None and diagnostics["rejected"]["heat_model_not_ready"]
    ctx.climate_inputs["load_excludes_hvac"] = False
    assert optimise(ctx, DEFAULT_OPTIONS, {})[1]["rejected"]["household_load_hvac_provenance_missing"]
    ctx.climate_inputs["load_excludes_hvac"] = True
    ctx.climate_inputs["zones"] = {"climate.room": {}}
    assert optimise(ctx, DEFAULT_OPTIONS, {})[1]["rejected"]["zone_or_humidity_model_not_ready"]
    assert simulate(ctx, {}, DEFAULT_OPTIONS, mode="heat") is None
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, {}, {}) is None


def test_economic_runtime_learning_legacy_and_observation():
    ctx = context()
    assert economic_actions(ctx, DEFAULT_OPTIONS, []) == []
    assert ctx.climate_decision["status"] == "learning"
    ctx.climate_engine = {"status": "active", "ever_active": True}
    assert economic_actions(ctx, DEFAULT_OPTIONS, []) == []
    ctx.hvac_control = {"economic_policy_version": 1}
    actions = economic_actions(ctx, DEFAULT_OPTIONS, [])
    assert actions[0].kind == ActionKind.RELEASE_HVAC
    assert actions[0].asset == ActionAsset.DAIKIN
    ctx.hvac_control = {}
    ctx.climate_inputs = {}
    assert economic_actions(ctx, DEFAULT_OPTIONS, []) == []


def simulation_model():
    observations = [
        row(
            NOW - timedelta(days=7 * day) + timedelta(minutes=minute),
            temperature=temp,
            power_kw=max(0, (23 - temp) * 0.3),
            target=21,
        )
        for day in range(1, 7)
        for minute in range(-30, 61, 5)
        for temp in (20, 21, 22, 23, 24)
    ]
    return {
        **ready_model(),
        "normal": observations,
        "physical": {
            mode: {
                "coefficients": [0.05, 1.5 if mode == "heat" else 0],
                "outdoor_low": 0,
                "outdoor_high": 40,
                "enhanced": False,
                "active_power": 1.0,
            }
            for mode in ("heat", "off")
        },
        "validation": {
            "heat": {"blockers": [], "temperature_p90": 0, "energy_error": 0},
            "cool": {"blockers": ["not_ready"]},
        },
    }


def test_real_candidate_search_saves_money_and_restores_thermal_state():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    model = simulation_model()
    baseline = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert baseline is not None
    candidate, decision = optimise(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}, model)
    assert candidate is not None
    assert candidate.expected_saving > 0
    assert candidate.conservative_saving > 0
    assert abs(candidate.trajectory.temperatures[-1] - baseline.temperatures[-1]) <= 0.25
    assert decision["currency"] == "AUD"
    assert decision["baseline"]["cost"] > decision["candidate"]["cost"]
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, decision) is not None


def test_explicit_climate_windows_resume_normal_power_at_each_exact_end():
    ctx = context(6)
    model = simulation_model()
    # Keep the modeled room comfortable while testing exact command boundaries.
    for fit in model["physical"].values():
        fit["coefficients"] = [0, 0]
    baseline = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    candidate = simulate(
        ctx,
        model,
        DEFAULT_OPTIONS,
        mode="heat",
        fixed_windows=dict.fromkeys((0, 3), ClimateSetting("heat", 20)),
    )
    assert baseline is not None and candidate is not None
    assert candidate.powers_kw[0] == candidate.powers_kw[3] == 0
    for index in (1, 2, 4, 5):
        assert candidate.powers_kw[index] == baseline.powers_kw[index]


def test_real_economic_actions_keep_one_lifecycle_and_one_monetary_benefit():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}
    actions = economic_actions(ctx, options, [])
    assert len(actions) == 3
    identity = actions[0].desired_state["lifecycle_id"]
    assert sum(action.expected_cost_delta is not None for action in actions) == 1
    repeated = economic_actions(ctx, options, [])
    assert repeated[0].desired_state["lifecycle_id"] == identity
    assert ctx.climate_engine["opportunities"] == 1
    ctx.hvac_control = deepcopy(actions[0].desired_state)
    repeated = economic_actions(ctx, options, [])
    assert repeated[0].desired_state["lifecycle_id"] == identity
    assert all(action.expected_cost_delta is None for action in repeated)


def test_chronological_validation_uses_complete_windows_and_earlier_days():
    rows = physical_rows(days=16)
    result = validate(rows, "heat", "UTC", 30)
    assert result.windows > 0 and result.active_episodes > 0
    assert result.days == 16
    assert result.temperature_mae < 999
    assert result.state_accuracy > 0
    corrupted = deepcopy(rows)
    corrupted[-4]["at"] = "invalid"
    corrupted[-8]["provenance"] = "manual"
    assert validate(corrupted, "heat", "UTC", 30).windows <= result.windows


@pytest.mark.parametrize("mode", ["heat", "cool"])
@pytest.mark.parametrize("minutes", [30, 720])
def test_daily_validation_uses_the_history_index_without_changing_predictions(monkeypatch, mode, minutes):
    from custom_components.ha_energy_planner import climate_learning as module

    rows = physical_rows(mode=mode, days=10)
    if minutes == 720:
        # The last holdout crosses Melbourne's repeated hour and the UTC date boundary.
        start = datetime(2026, 4, 4, 12, tzinfo=UTC)
        rows = [
            {**rows[i % 48], "at": (start - timedelta(days=day) + timedelta(minutes=5 * i)).isoformat()}
            for day in range(7, -1, -1)
            for i in range(145)
        ]
        rows[10]["provenance"] = "manual"
        del rows[20]
        # Keep this long lookup within the synthetic history's temperature support.
        monkeypatch.setattr(module, "temperature_step", lambda model, sample, hours: 21.0)
    timezone = "Australia/Melbourne"
    original_init = module.NormalHistoryIndex.__init__
    scans = {}

    def capture_history(index, history, zone):
        scans[index] = history
        original_init(index, history, zone)

    monkeypatch.setattr(module.NormalHistoryIndex, "__init__", capture_history)
    with monkeypatch.context() as baseline:
        baseline.setattr(module.NormalHistoryIndex, "candidates", lambda index, local: scans[index])
        expected = validate(rows, mode, timezone, minutes)

    scans.clear()
    assert validate(rows, mode, timezone, minutes) == expected
    assert expected.windows > 0
    # Each eligible day has one index containing only preceding days.
    normal = [item for item in rows if item["provenance"] == "normal"]
    days = sorted({item["at"][:10] for item in normal})
    assert list(scans.values()) == [[item for item in normal if item["at"][:10] < day] for day in days[7:]]


def test_missing_sensor_units_and_datetime_helpers():
    item = SimpleNamespace(state="10", attributes={"unit_of_measurement": "bad"}, last_updated=NOW)
    arrival = SimpleNamespace(state="unknown", attributes={"timestamp": (NOW + timedelta(hours=1)).timestamp()})
    states = {"sensor.a": item, "input_datetime.arrival": arrival}
    data = {"hvac_humidity_entity": "sensor.a", "hvac_arrival_entity": "input_datetime.arrival"}
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    result = read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=2), {})
    assert result["arrival"] and result["humidity"] is None
    arrival.attributes["timestamp"] = 1e100
    assert read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=2), {})["arrival"] is None
    data["hvac_zone_mappings"] = {"bad": {}}
    assert not read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=2), {})[
        "configuration_valid"
    ]


def test_battery_configuration_missing_soc_and_backup_policy():
    ctx = context(2)
    ctx.climate_inputs["battery_configured"] = True
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS) is None
    ctx.current_battery_soc_percent = 50
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS) is None
    ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "backup"
    assert site_cost(ctx, (1, 1), DEFAULT_OPTIONS).import_kwh == pytest.approx(1 / 6)


def test_matched_baseline_stays_off_when_normal_controls_stay_off():
    ctx = context()
    ctx.current_hvac_mode = "off"
    model = simulation_model()
    model["normal"] = [{**item, "power_kw": 0, "mode": "off"} for item in model["normal"]]
    trajectory = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert trajectory and sum(trajectory.powers_kw) == 0
    assert optimise(ctx, DEFAULT_OPTIONS, model)[0] is None


def test_humidity_and_zone_constraints_use_shared_power():
    ctx = context()
    model = simulation_model()
    ctx.climate_inputs.update(humidity=50, maximum_humidity=60)
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    model["humidity"] = {"ready": True, "coefficients": [0, 0, 0, 0], "residual": 0}
    valid = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", conservative=True)
    assert valid and valid.humidities == (50,) * 6
    ctx.climate_inputs["humidity"] = 65
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.climate_inputs["humidity"] = 50
    model["humidity"]["coefficients"][0] = 200
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    model["humidity"]["coefficients"][0] = 0
    ctx.climate_inputs["zones"] = {"climate.room": {"temperature": 21, "low": 20, "high": 24, "occupied": True}}
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    model["rooms"] = {"climate.room": {"physical": model["physical"], "humidity": model["humidity"]}}
    room = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", conservative=True)
    assert room and room.powers_kw == valid.powers_kw
    assert "climate.room" in room.zones
    ctx.climate_inputs["zones"]["climate.room"]["low"] = 23
    predicted = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert predicted is not None and comfort_valid(ctx, predicted, predicted, DEFAULT_OPTIONS)
    ctx.climate_inputs["zones"]["climate.room"].update(low=20, maximum_humidity=60)
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.climate_inputs["zones"]["climate.room"]["humidity"] = 50
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is not None
    ctx.climate_inputs["zones"]["climate.room"]["temperature"] = None
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None


def test_simulator_rejects_missing_weather_solar_demand_and_comfort():
    ctx = context()
    model = simulation_model()
    ctx.slots[0].outdoor_temperature_forecast_c = None
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.slots[0].outdoor_temperature_forecast_c = 10
    model["physical"]["heat"]["enhanced"] = True
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    model["physical"]["heat"]["enhanced"] = False
    model["physical"]["heat"]["outdoor_low"] = 11
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.occupied_temperature_low_c = None
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    assert not comfort_valid(ctx, ClimateTrajectory((), ()), ClimateTrajectory((), ()), DEFAULT_OPTIONS)


def test_observation_period_is_persisted_and_not_counted_per_refresh():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
        "opportunities": 9,
        "observation_cadence_version": 1,
    }
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}
    assert economic_actions(ctx, options, []) == []
    assert ctx.climate_engine["opportunities"] == 10
    assert ctx.climate_decision["observing"]
    assert economic_actions(ctx, options, []) == []
    assert ctx.climate_engine["opportunities"] == 10
    assert ctx.climate_engine["observation_prediction"]["estimated"]


def test_command_time_authority_cannot_be_forged_by_a_saving():
    from custom_components.ha_energy_planner.climate_runtime import command_rejection

    options = dict(DEFAULT_OPTIONS)
    identity = climate_identity({}, options)
    desired = {
        "economic_policy_version": 1,
        "configuration_identity": identity,
        "lifecycle_id": "one",
        "period_end": NOW + timedelta(hours=1),
    }
    engine = {"identity": identity, "status": "active", "scheduled": {"lifecycle_id": "one"}}
    assert command_rejection(None, {}, options, {}, {}, NOW) is None
    assert command_rejection(None, {}, options, {}, desired, NOW) == "economic_climate_not_active"
    assert (
        command_rejection(None, {"daikin_climate_entity": "climate.changed"}, options, engine, desired, NOW)
        == "economic_climate_configuration_changed"
    )
    assert (
        command_rejection(None, {}, options, {**engine, "scheduled": {}}, desired, NOW)
        == "economic_climate_schedule_superseded"
    )
    assert command_rejection(None, {}, options, engine, desired, NOW) is None
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda key: None))
    assert command_rejection(hass, {}, options, engine, desired, NOW) == "economic_climate_power_not_measured"
    measured_data = {"hvac_power_source_type": "measured"}
    measured_identity = climate_identity(measured_data, options)
    assert (
        command_rejection(
            hass,
            measured_data,
            options,
            {**engine, "identity": measured_identity},
            {**desired, "configuration_identity": measured_identity},
            NOW,
        )
        is None
    )
    assert (
        command_rejection(hass, {}, options, engine, {**desired, "period_end": NOW}, NOW)
        == "economic_climate_window_ended"
    )
    assert (
        command_rejection(hass, {}, options, engine, {**desired, "arrival": NOW.isoformat()}, NOW)
        == "economic_climate_arrival_changed"
    )


def test_revalidation_rejects_changed_identity_expiry_and_incomplete_horizon():
    ctx = context()
    schedule = {
        "start": NOW.isoformat(),
        "stop": (NOW + timedelta(minutes=5)).isoformat(),
        "release": (NOW + timedelta(minutes=20)).isoformat(),
        "identity": "changed",
        "mode": "heat",
        "target": 22,
    }
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, {}, schedule) is None
    schedule["identity"] = "id"
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, {}, schedule) is None
    schedule["release"] = (NOW + timedelta(days=1)).isoformat()
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, {}, schedule) is None


def test_physical_training_rejects_bad_pairs_and_wrong_direction():
    rows = physical_rows()
    rows[1]["at"] = "bad"
    rows[5]["temperature"] = 200
    rows[10]["irradiance"] = None
    assert fit_physical(rows)
    broken = physical_rows()
    for item in broken:
        item["temperature"] = 42 - item["temperature"]
    assert "heat" not in fit_physical(broken)
    assert ridge([[0]], [0]) == [0]
    assert fit_humidity([{**item, "humidity": None} for item in rows]) == {}
    active = [row(NOW - timedelta(minutes=i * 5), power_kw=1) for i in range(30)]
    table = [{"temperature": 0, "cop": 2}, {"temperature": 20, "cop": 4}]
    assert electrical_power(active, "heat", 10, table) == pytest.approx(1)


def test_solver_failure_and_validation_missing_predictions(monkeypatch):
    from custom_components.ha_energy_planner import climate_learning as module

    assert ridge([[1e20, 1e20]], [1]) is None
    rows = physical_rows(days=16)
    monkeypatch.setattr(module, "neighbours", lambda *args: None)
    assert validate(rows, "heat", "UTC", 30).windows == 0
    monkeypatch.undo()
    monkeypatch.setattr(module, "temperature_step", lambda *args: None)
    assert validate(rows, "heat", "UTC", 30).windows == 0
    monkeypatch.undo()
    monkeypatch.setattr(module, "ridge", lambda *args: None)
    assert fit_humidity(rows) == {}
    monkeypatch.undo()
    monkeypatch.setattr(module, "ridge", lambda *args: [0.1, -1])
    assert "heat" not in fit_physical(physical_rows())
    monkeypatch.setattr(module, "ridge", lambda *args: [0.1, 1])
    assert "cool" not in fit_physical(physical_rows("cool"))
    assert (
        cop_at(
            [{"temperature": 0, "cop": 2}, {"temperature": float("nan"), "cop": 3}, {"temperature": 20, "cop": 4}], 10
        )
        is None
    )


def test_invalid_forecast_and_unsupported_operating_state():
    ctx = context()
    model = simulation_model()
    ctx.occupied_temperature_low_c = None
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["comfort_inputs_unavailable"]
    ctx.occupied_temperature_low_c = 20
    ctx.slots[0].outdoor_temperature_forecast_c = None
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["baseline_unsupported"]
    ctx.slots[0].outdoor_temperature_forecast_c = 10
    ctx.slots[0].pv_forecast_kw = None
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["site_energy_evidence_missing"]
    ctx.slots[0].pv_forecast_kw = 0
    ctx.climate_inputs["target"] = None
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["normal_target_missing"]
    ctx.climate_inputs["target"] = 21
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=5)).isoformat()
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    model["normal"] = []
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.current_hvac_temperature_c = 18
    baseline = ClimateTrajectory((18, 19, 19.5, 20, 21, 21), (1,) * 6)
    slower = ClimateTrajectory((17, 18, 19, 20, 21, 21), (1,) * 6)
    assert not comfort_valid(ctx, slower, baseline, DEFAULT_OPTIONS)


def test_candidate_constraints_fail_closed_when_cost_evidence_changes(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module

    ctx = context(4)
    model = simulation_model()
    reference = ClimateTrajectory((21,) * 4, (1,) * 4, active_modes=("heat",) * 4)
    modified = ClimateTrajectory((21,) * 4, (2,) * 4)
    monkeypatch.setattr(module, "simulate", lambda *args, **kw: modified if "start" in kw else reference)
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["insufficient_saving"]
    monkeypatch.setattr(module, "comfort_valid", lambda *args: False)
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["comfort_limit"]
    monkeypatch.setattr(module, "comfort_valid", lambda *args: True)
    real_cost = module.site_cost
    monkeypatch.setattr(
        module, "site_cost", lambda c, p, o, **kw: None if p == modified.powers_kw else real_cost(c, p, o, **kw)
    )
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["site_energy_evidence_missing"]
    monkeypatch.setattr(
        module, "site_cost", lambda c, p, o, **kw: SiteCost(0, 0, 0, 0, 1 if p == modified.powers_kw else 2)
    )
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]["rejected"]["terminal_battery_deficit"]
    schedule = {
        "start": NOW.isoformat(),
        "stop": (NOW + timedelta(minutes=5)).isoformat(),
        "release": (NOW + timedelta(minutes=10)).isoformat(),
        "identity": "id",
        "mode": "heat",
        "target": 22,
    }
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None
    monkeypatch.setattr(module, "site_cost", lambda *a, **kw: None)
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None
    monkeypatch.setattr(
        module, "simulate", lambda *args, **kw: ClimateTrajectory((25,) * 4, (1,) * 4) if "start" in kw else reference
    )
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None


def test_readiness_keeps_authority_for_one_daily_accuracy_failure():
    ctx = context()
    model = ready_model()
    state = update_readiness({}, model, ctx, DEFAULT_OPTIONS)
    ctx.created_at += timedelta(days=1)
    model["trained_at"] = ctx.created_at.isoformat()
    state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
    assert state["status"] == "active"
    for values in model["validation"].values():
        values["blockers"] = ["energy_error"]
    for expected in ["active", "degraded"]:
        ctx.created_at += timedelta(days=1)
        model["trained_at"] = ctx.created_at.isoformat()
        state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
        assert state["status"] == expected


def test_observation_closure_distinguishes_actual_from_predicted_energy():
    from custom_components.ha_energy_planner.climate_learning import finish_observation

    state = {
        "observation_started_at": NOW.isoformat(),
        "observation_until": (NOW + timedelta(minutes=10)).isoformat(),
        "observation_prediction": {
            "qualified": True,
            "power_source_type": "measured",
            "baseline_powers_kw": [1, 1],
            "baseline_slots": [NOW.isoformat(), (NOW + timedelta(minutes=5)).isoformat()],
        },
    }
    rows = [row(NOW + timedelta(minutes=i * 5)) for i in range(3)]
    finish_observation(state, rows, NOW + timedelta(minutes=10))
    assert state["comparisons"][0]["actual_hvac_kwh"] == pytest.approx(1 / 6)
    assert state["comparisons"][0]["energy_absolute_error_kwh"] == 0
    finish_observation(state, rows, NOW + timedelta(minutes=15))
    assert len(state["comparisons"]) == 1
    state.pop("observation_closed_at")
    rows[1]["provenance"] = "manual"
    finish_observation(state, rows, NOW + timedelta(minutes=15))
    assert not state["comparisons"][-1]["valid"]


def test_unknown_policy_and_stale_command_sensor():
    from custom_components.ha_energy_planner.climate_runtime import command_rejection

    assert (
        command_rejection(None, {}, {}, {}, {"economic_policy_version": 2}, NOW)
        == "economic_climate_policy_version_unknown"
    )
    data = {"hvac_humidity_entity": "sensor.humidity"}
    identity = climate_identity(data, DEFAULT_OPTIONS)
    state = {"status": "active", "identity": identity, "scheduled": {"lifecycle_id": "one"}}
    desired = {
        "economic_policy_version": 1,
        "configuration_identity": identity,
        "lifecycle_id": "one",
        "period_end": NOW + timedelta(hours=1),
    }
    sensor = SimpleNamespace(state="50", attributes={"unit_of_measurement": "%"}, last_updated=NOW - timedelta(days=1))
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: sensor))
    assert (
        command_rejection(hass, data, DEFAULT_OPTIONS, state, desired, NOW) == "economic_climate_live_evidence_missing"
    )


def test_economic_lifecycle_not_interpreted_by_legacy_policy():
    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.planner_hvac import HVACPlanningPolicy

    ctx = context()
    ctx.hvac_control = {"economic_policy_version": 1}
    assert HVACPlanningPolicy(DEFAULT_OPTIONS, {})._hvac_lifecycle_actions(ctx, NOW, NOW + timedelta(minutes=5)) == []
    executor = Executor(SimpleNamespace(data={}), options=DEFAULT_OPTIONS)
    action = SimpleNamespace(desired_state={"economic_policy_version": 1})
    assert executor._control_rejection_reason(action, NOW) == "economic_climate_not_active"


def test_runtime_revalidates_coasting_and_handles_policy_transitions():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}
    actions = economic_actions(ctx, options, [])
    ctx.hvac_control = deepcopy(actions[0].desired_state)
    ctx.climate_engine["observation_until"] = (NOW + timedelta(hours=1)).isoformat()
    assert economic_actions(ctx, options, [])[0].kind == ActionKind.SET_HVAC
    assert ctx.climate_engine["observation_invalid_reason"] == "unqualified_or_intervened"
    ctx.climate_engine.pop("observation_until", None)
    ctx.climate_engine["scheduled"]["identity"] = "changed"
    assert economic_actions(ctx, options, [])[0].kind == ActionKind.RELEASE_HVAC
    ctx.hvac_control = {}
    ctx.climate_engine["scheduled"] = {}
    ctx.climate_engine["status"] = "ready_observing"
    assert economic_actions(ctx, options, []) == []
    ctx.climate_engine["status"] = "active"
    ctx.hvac_control = {"phase": "preconditioning"}
    assert economic_actions(ctx, options, []) == []


def test_input_numeric_temperature_and_presence_mapping():
    states = {
        "sensor.temp": SimpleNamespace(state="20", attributes={"unit_of_measurement": "°C"}, last_updated=NOW),
        "binary_sensor.present": SimpleNamespace(state="on", attributes={}, last_updated=NOW),
    }
    data = {
        "climate_zone_entities": ["climate.room"],
        "hvac_zone_mappings": {"climate.room": {"temperature": "sensor.temp", "presence": "binary_sensor.present"}},
    }
    result = read_climate_inputs(
        SimpleNamespace(states=SimpleNamespace(get=states.get)),
        data,
        DEFAULT_OPTIONS,
        NOW,
        NOW + timedelta(hours=1),
        {},
    )
    assert result["zones"]["climate.room"]["temperature"] == 20
    assert result["zones"]["climate.room"]["occupied"] is True


def test_climate_fixture_contracts_and_replay():
    import json
    import runpy
    from pathlib import Path

    from custom_components.ha_energy_planner.replay import run_replay_file

    root = Path(__file__).resolve().parents[1]
    for script, fixture in [
        ("validate-live-schema-fixture.py", "live_schema/climate_optional_inputs.json"),
        ("validate-real-history-fixture.py", "history/climate_provenance.json"),
    ]:
        validator = runpy.run_path(str(root / "scripts" / script))["_validate_fixture"]
        data = json.loads((root / "tests/fixtures" / fixture).read_text())
        assert validator(data)["ok"]
        data["expected"] = {key: None for key in data["expected"]}
        with pytest.raises(ValueError, match="Climate fixture mismatch"):
            validator(data)
    replay = run_replay_file(root / "tests/fixtures/replay/climate_economic_authority.json")
    assert replay.rejected_action_count == 1
    assert [v.code for v in replay.action_results[0].violations] == ["economic_climate_authority_missing"]


def test_owned_coast_preserves_original_period_boundaries_after_refresh():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}
    actions = economic_actions(ctx, options, [])
    ctx.hvac_control = deepcopy(actions[0].desired_state)
    scheduled_stop = instant(ctx.climate_engine["scheduled"]["stop"])
    steps = int((scheduled_stop - NOW).total_seconds() / 300)
    ctx.current_hvac_temperature_c = ctx.climate_decision["temperatures"][steps - 1]
    ctx.created_at = scheduled_stop
    ctx.slots = ctx.slots[steps:]
    continued = economic_actions(ctx, options, [])
    assert all(action.desired_state.get("phase") != "preconditioning" for action in continued)
    assert continued[0].desired_state["period_start"] == scheduled_stop
    assert continued[0].desired_state["lifecycle_id"] == actions[0].desired_state["lifecycle_id"]


def test_room_readiness_and_unoccupied_humidity_prediction():
    ctx = context()
    model = simulation_model()
    ctx.climate_inputs["zones"] = {
        "climate.room": {"temperature": 21, "humidity": 50, "maximum_humidity": 60, "occupied": False}
    }
    assert (
        "room_model_not_ready:climate.room"
        in update_readiness({}, model, ctx, DEFAULT_OPTIONS)["modes"]["heat"]["blockers"]
    )
    model["rooms"] = {
        "climate.room": {
            "physical": model["physical"],
            "days": 14,
            "validation": {"heat": {"blockers": [], "temperature_p90": 0}},
            "humidity": {"ready": True, "coefficients": [0, 0, 0, 0], "residual": 0},
        }
    }
    assert (
        "room_model_not_ready:climate.room"
        not in update_readiness({}, model, ctx, DEFAULT_OPTIONS)["modes"]["heat"]["blockers"]
    )
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", conservative=True)
    assert optimise(ctx, DEFAULT_OPTIONS, model)[1]
    model["rooms"]["climate.room"]["humidity"]["coefficients"][0] = 200
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None


def test_stale_solar_forecast_and_missing_declared_sensor_are_not_fresh():
    data = {"hvac_irradiance_forecast_entity": "sensor.forecast", "hvac_humidity_entity": "sensor.missing"}
    state = SimpleNamespace(state="1", attributes={"issued_at": (NOW - timedelta(days=1)).isoformat(), "forecast": []})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: state if entity == "sensor.forecast" else None))
    result = read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})
    assert result["irradiance_forecast"] == []
    assert result["sources"]["sensor.missing"]["fresh"] is False


def test_outdoor_humidity_feature_is_used_only_with_available_evidence():
    from custom_components.ha_energy_planner.climate_learning import humidity_rate

    rows = [{**r, "outdoor_humidity": 45} for r in physical_rows()]
    humidity = fit_humidity(rows)
    assert humidity["outdoor"]
    assert humidity_rate(humidity, 21, 1, 50, 45) == 0
    assert humidity_rate(humidity, 21, 1, 50, None) is None
    weather = SimpleNamespace(state="cloudy", attributes={"humidity": 45}, last_updated=NOW)
    data = {"weather_entity": "weather.home"}
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: weather))
    assert read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})["outdoor_humidity"] == 45
    weather.attributes["humidity"] = 150
    assert (
        read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})["outdoor_humidity"] is None
    )
    ctx = context()
    model = simulation_model()
    model["humidity"] = humidity
    ctx.climate_inputs.update(humidity=50, maximum_humidity=60)
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None
    ctx.climate_inputs["zones"] = {"climate.room": {"temperature": 21, "humidity": 50, "maximum_humidity": 60}}
    ctx.climate_inputs.pop("maximum_humidity")
    model["rooms"] = {"climate.room": {"physical": model["physical"], "humidity": humidity}}
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is None


def test_conservative_savings_allow_lower_normal_consumption():
    from custom_components.ha_energy_planner.climate_optimizer import lower_baseline_power

    model = simulation_model()
    model["validation"]["heat"]["energy_error"] = 0.2
    lower = lower_baseline_power(model, "heat", (1, 2))
    assert lower == pytest.approx((0.8, 1.6))
    assert site_cost(context(2), lower, DEFAULT_OPTIONS).cost < site_cost(context(2), (1, 2), DEFAULT_OPTIONS).cost
    assert lower_baseline_power({}, "heat", (1, 2)) == (0, 0)
    data = {"hvac_cop_table": {"heat": [{"temperature": "0", "cop": "2"}, {"temperature": "10", "cop": "3"}]}}
    parsed = read_climate_inputs(
        SimpleNamespace(states=SimpleNamespace(get=lambda key: None)),
        data,
        DEFAULT_OPTIONS,
        NOW,
        NOW + timedelta(hours=1),
        {},
    )
    assert cop_at(parsed["cop_table"]["heat"], 5) == 2.5


@pytest.mark.parametrize(
    "mode,phase,temperature,handoff",
    [
        ("heat", "peak_coast", 20, True),
        ("heat", "peak_coast", 24, False),
        ("cool", "peak_coast", 20, False),
        ("cool", "peak_coast", 24, True),
        ("heat", "preconditioning", 20, False),
        ("heat", "preconditioning", 24, False),
        ("cool", "preconditioning", 20, False),
        ("cool", "preconditioning", 24, False),
    ],
)
def test_economic_comfort_handoff_matches_existing_directional_safety(mode, phase, temperature, handoff):
    ctx = context()
    ctx.current_hvac_temperature_c = temperature
    ctx.hvac_control = {
        "economic_policy_version": 1,
        "phase": phase,
        "mode": mode,
        "precondition_end": NOW + timedelta(minutes=5),
        "period_end": NOW + timedelta(minutes=20),
    }
    result = economic_actions(ctx, DEFAULT_OPTIONS, [])
    assert (result[0].desired_state["release_reason"] == "hvac_comfort_handoff") is handoff
    if handoff:
        assert result[0].desired_state["released_until"] == NOW + timedelta(minutes=20)


def test_economic_comfort_hold_expires_without_legacy_fallback():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}
    ctx.hvac_control = {"released_until": NOW + timedelta(minutes=5)}
    assert economic_actions(ctx, options, []) == []
    ctx.hvac_control = {"released_until": NOW - timedelta(minutes=5)}
    result = economic_actions(ctx, options, [])
    assert result[0].desired_state["economic_policy_version"] == 1


def test_switching_to_legacy_restores_economic_ownership():
    ctx = context()
    ctx.hvac_control = {"economic_policy_version": 1}
    actions = economic_actions(ctx, {**DEFAULT_OPTIONS, "hvac_decision_policy": "legacy"}, [])
    assert len(actions) == 1 and actions[0].kind == ActionKind.RELEASE_HVAC
    ctx.climate_inputs = {}
    assert economic_actions(ctx, DEFAULT_OPTIONS, [])[0].kind == ActionKind.RELEASE_HVAC


def test_arrival_requires_comfort_even_when_normal_controls_would_stay_uncomfortable():
    ctx = context(2)
    ctx.current_hvac_temperature_c = 18
    ctx.occupancy_state = OccupancyState.AWAY
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=10)).isoformat()
    baseline = ClimateTrajectory((18, 18), (0, 0))
    assert not comfort_valid(ctx, ClimateTrajectory((18.5, 19), (1, 1)), baseline, DEFAULT_OPTIONS)
    assert comfort_valid(ctx, ClimateTrajectory((19, 20), (1, 1)), baseline, DEFAULT_OPTIONS)


def test_observation_bucket_is_invalidated_by_later_intervention():
    ctx = context()
    state = observe({}, ctx, 20)
    ctx.created_at += timedelta(minutes=1)
    ctx.hvac_control = {"phase": "preconditioning"}
    state = observe(state, ctx, 20)
    assert len(state["observations"]) == 1
    assert state["observations"][0]["provenance"] == "planner"
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control = {}
    ctx.input_issues = ["daikin_power_stale"]
    assert len(observe(state, ctx, 20)["observations"]) == 1


def test_readiness_recovery_requires_new_validations_and_actual_recent_windows():
    ctx = context()
    model = ready_model()
    state = update_readiness({}, model, ctx, DEFAULT_OPTIONS)
    ctx.created_at += timedelta(days=1)
    model["trained_at"] = ctx.created_at.isoformat()
    state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
    assert state["status"] == "active"
    ctx.current_hvac_power_kw = None
    state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
    ctx.current_hvac_power_kw = 1
    state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
    assert state["status"] == "degraded"
    for expected in ("degraded", "active"):
        ctx.created_at += timedelta(days=1)
        model["trained_at"] = ctx.created_at.isoformat()
        state = update_readiness(state, model, ctx, DEFAULT_OPTIONS)
        assert state["status"] == expected
    ctx.created_at += timedelta(days=15)
    model["trained_at"] = ctx.created_at.isoformat()
    assert update_readiness(state, model, ctx, DEFAULT_OPTIONS)["status"] == "degraded"


def test_revalidation_applies_acquisition_minimum_and_conservative_battery_floor(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module

    ctx = context(4)
    schedule = {
        "start": NOW.isoformat(),
        "stop": (NOW + timedelta(minutes=5)).isoformat(),
        "release": (NOW + timedelta(minutes=10)).isoformat(),
        "identity": "id",
        "mode": "heat",
        "target": 22,
    }
    base = ClimateTrajectory((21,) * 4, (2,) * 4, active_modes=("heat",) * 4)
    candidate = ClimateTrajectory((21,) * 4, (1,) * 4)
    monkeypatch.setattr(module, "simulate", lambda *a, **kw: candidate if "start" in kw else base)

    def cost(c, powers, options, conservative=False):
        return SiteCost(
            0.2 if powers == base.powers_kw else 0.1,
            0,
            0,
            0,
            1 if conservative and powers == candidate.powers_kw else 2,
        )

    monkeypatch.setattr(module, "site_cost", cost)
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, simulation_model(), schedule) is None
    ctx.hvac_control = {"economic_policy_version": 1}
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, simulation_model(), schedule) is None
    monkeypatch.setattr(
        module, "site_cost", lambda c, p, o, **kw: SiteCost(0.2 if p == base.powers_kw else 0.1, 0, 0, 0, 2)
    )
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, simulation_model(), schedule) is not None


@pytest.mark.parametrize("interval", [5, 15, 30])
def test_observation_energy_uses_forecast_timestamps(interval):
    from custom_components.ha_energy_planner.climate_learning import finish_observation

    end = NOW + timedelta(minutes=30)
    state = {
        "observation_started_at": NOW.isoformat(),
        "observation_until": end.isoformat(),
        "observation_prediction": {
            "qualified": True,
            "power_source_type": "measured",
            "baseline_slots": [(NOW + timedelta(minutes=i)).isoformat() for i in range(0, 30, interval)],
            "baseline_powers_kw": [2] * (30 // interval),
            "interval_minutes": interval,
        },
    }
    rows = [row(NOW + timedelta(minutes=i)) for i in range(0, 31, 5)]
    finish_observation(state, rows, end)
    result = state["comparisons"][-1]
    assert result["valid"]
    assert result["actual_hvac_kwh"] == 0.5
    assert result["predicted_hvac_kwh"] == pytest.approx(1)
    state.pop("observation_closed_at")
    state["observation_prediction"]["baseline_slots"] = ["invalid"]
    finish_observation(state, rows, end)
    assert not state["comparisons"][-1]["valid"]


@pytest.mark.parametrize("invalid_end", [False, True])
def test_observation_energy_uses_partial_interval_ends(invalid_end):
    from custom_components.ha_energy_planner.climate_learning import finish_observation

    end = NOW + timedelta(minutes=15)
    state = {
        "observation_started_at": NOW.isoformat(),
        "observation_until": end.isoformat(),
        "observation_prediction": {
            "qualified": True,
            "power_source_type": "measured",
            "baseline_slots": [NOW.isoformat(), (NOW + timedelta(minutes=2)).isoformat()],
            "baseline_ends": ["invalid" if invalid_end else (NOW + timedelta(minutes=2)).isoformat(), end.isoformat()],
            "baseline_powers_kw": [3, 1],
            "interval_minutes": 15,
        },
    }
    finish_observation(state, [row(NOW + timedelta(minutes=i)) for i in range(0, 16, 5)], end)
    result = state["comparisons"][-1]
    assert result["valid"] is (not invalid_end)
    if not invalid_end:
        assert result["predicted_hvac_kwh"] == pytest.approx(19 / 60)


def test_room_without_presence_uses_household_occupancy():
    ctx = context()
    model = simulation_model()
    ctx.climate_inputs["zones"] = {"climate.room": {"temperature": 18, "occupied": None}}
    model["rooms"] = {"climate.room": {"physical": model["physical"]}}
    ctx.occupancy_state = OccupancyState.AWAY
    model["normal"] = [{**r, "occupied": "away"} for r in model["normal"]]
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat") is not None
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=5)).isoformat()
    model["normal"] += [{**r, "occupied": "occupied"} for r in model["normal"]]
    predicted = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert predicted is not None and not comfort_valid(ctx, predicted, predicted, DEFAULT_OPTIONS)


def test_horizon_interval_and_occupancy_changes_invalidate_climate_identity():
    original = climate_identity({}, DEFAULT_OPTIONS)
    for key, value in (("planning_horizon_hours", 12), ("planning_interval_minutes", 15)):
        assert climate_identity({}, {**DEFAULT_OPTIONS, key: value}) != original
    assert climate_identity({"person_entities": ["person.someone"]}, DEFAULT_OPTIONS) != original


@pytest.mark.parametrize("value,unit", [("unknown", "%"), ("nan", "%"), ("50", "bad"), ("101", "%")])
def test_command_time_invalid_optional_values_are_not_fresh(value, unit):
    from custom_components.ha_energy_planner.climate_runtime import command_rejection

    data = {"hvac_humidity_entity": "sensor.humidity"}
    identity = climate_identity(data, DEFAULT_OPTIONS)
    state = {"status": "active", "identity": identity, "scheduled": {"lifecycle_id": "one"}}
    desired = {
        "economic_policy_version": 1,
        "configuration_identity": identity,
        "lifecycle_id": "one",
        "period_end": NOW + timedelta(hours=1),
    }
    sensor = SimpleNamespace(state=value, attributes={"unit_of_measurement": unit}, last_updated=NOW)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: sensor))
    assert (
        command_rejection(hass, data, DEFAULT_OPTIONS, state, desired, NOW) == "economic_climate_live_evidence_missing"
    )


def test_search_limit_does_not_grant_authority_from_a_partial_comparison(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module

    ctx = context()
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    # The first candidate can be profitable; truncation must still discard it.
    monkeypatch.setattr(module, "MAX_SEARCH_SLOT_EVALUATIONS", 12)
    candidate, decision = optimise(ctx, DEFAULT_OPTIONS, simulation_model())
    assert candidate is None
    assert decision["rejected"]["search_work_limit"] == 1


def test_validation_does_not_use_future_mode_and_checks_intermediate_errors(monkeypatch):
    from custom_components.ha_energy_planner import climate_learning as module
    from custom_components.ha_energy_planner.climate_models import BaselinePrediction

    rows = [
        row(
            NOW - timedelta(days=8 - day) + timedelta(minutes=5 * i),
            mode="heat" if i == 0 else "off",
            temperature=25 if i == 3 else 21,
        )
        for day in range(8)
        for i in range(7)
    ]

    def predict(train, sample, timezone):
        assert sample["mode"] == "heat"
        local = datetime.fromisoformat(sample["at"]).astimezone(ZoneInfo(timezone))
        assert all(r["at"][:10] < sample["at"][:10] for r in train.candidates(local))
        return BaselinePrediction(0, 0, 21, 0, 5, "off", "off")

    monkeypatch.setattr(module, "neighbours", predict)
    monkeypatch.setattr(module, "fit_physical", lambda rows: {})
    monkeypatch.setattr(module, "temperature_step", lambda *a: 21)
    result = validate(rows, "heat", "UTC", 30)
    assert result.windows == 1 and result.last_window_at == rows[-1]["at"]
    assert result.temperature_mae > 0.5
    assert "temperature_mae" in result.blockers


def test_arrival_inside_slot_requires_comfort_at_arrival_instant():
    ctx = context(2)
    ctx.current_hvac_temperature_c = 18
    ctx.occupancy_state = OccupancyState.AWAY
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=2)).isoformat()
    assert not comfort_valid(
        ctx, ClimateTrajectory((20, 21), (1, 1)), ClimateTrajectory((18, 18), (0, 0)), DEFAULT_OPTIONS
    )
    ctx.current_hvac_temperature_c = 21
    assert comfort_valid(ctx, ClimateTrajectory((21, 21), (1, 1)), ClimateTrajectory((21, 21), (1, 1)), DEFAULT_OPTIONS)
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=7)).isoformat()
    trajectory = ClimateTrajectory((21, 21), (1, 1), temperature_lower=(20.5, 20.5), temperature_upper=(21.5, 21.5))
    assert comfort_valid(ctx, trajectory, trajectory, DEFAULT_OPTIONS)
    assert comfort_valid(ctx, ClimateTrajectory((21, 21), (1, 1)), trajectory, DEFAULT_OPTIONS)


def test_solar_interpolation_accepts_unaligned_planner_slots_without_extrapolation():
    from custom_components.ha_energy_planner.climate_optimizer import irradiance_at

    points = [{"at": NOW.isoformat(), "value": 0}, {"at": (NOW + timedelta(minutes=10)).isoformat(), "value": 100}]
    assert irradiance_at(points, NOW + timedelta(minutes=5, seconds=30)) == pytest.approx(55)
    assert irradiance_at(points, NOW) == 0
    assert irradiance_at(points, NOW - timedelta(seconds=1)) is None
    assert irradiance_at(points, NOW + timedelta(minutes=11)) is None


def test_room_readiness_requires_its_own_chronological_validation():
    ctx = context()
    ctx.climate_inputs["zones"] = {"climate.room": {}}
    model = ready_model()
    model["rooms"] = {
        "climate.room": {
            "physical": {"heat": {"coefficients": [1, 1]}},
            "days": 30,
            "validation": {"heat": {"blockers": ["temperature_p90"]}},
        }
    }
    result = update_readiness({}, model, ctx, DEFAULT_OPTIONS)
    assert "room_model_not_ready:climate.room" in result["modes"]["heat"]["blockers"]


def test_climate_energy_respects_grid_capacity_reserved_for_ev():
    ctx = context(1)
    ctx.slots[0].projected_ev_load_kw = 9
    assert site_cost(ctx, (1,), DEFAULT_OPTIONS) is not None
    assert site_cost(ctx, (2,), DEFAULT_OPTIONS) is None
    ctx.slots[0].projected_ev_load_kw = 0
    ctx.slots[0].pv_forecast_kw = 11
    assert site_cost(ctx, (0,), DEFAULT_OPTIONS) is None


def test_observation_starts_after_prediction_when_refresh_is_between_buckets():
    ctx = context()
    ctx.created_at += timedelta(seconds=30)
    for slot in ctx.slots:
        slot.valid_at += timedelta(seconds=30)
        slot.import_price = 5
    ctx.slots[0].import_price = 0
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    economic_actions(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01, "hvac_observation_cadence": 1}, [])
    assert instant(ctx.climate_engine["observation_started_at"]) > ctx.created_at


def test_optional_temperature_and_irradiance_units_fail_closed():
    data = {
        "climate_zone_entities": ["climate.room"],
        "hvac_zone_mappings": {"climate.room": {"temperature": "sensor.temp"}},
        "hvac_irradiance_entity": "sensor.sun",
    }
    from custom_components.ha_energy_planner.const import CONF_CLIMATE_ZONES

    data[CONF_CLIMATE_ZONES] = ["climate.room"]
    sensors = {
        entity: SimpleNamespace(state="1", attributes={"unit_of_measurement": "bad"}, last_updated=NOW)
        for entity in ("sensor.temp", "sensor.sun")
    }
    result = read_climate_inputs(
        SimpleNamespace(states=SimpleNamespace(get=sensors.get)),
        data,
        DEFAULT_OPTIONS,
        NOW,
        NOW + timedelta(hours=1),
        {},
    )
    assert result["zones"]["climate.room"]["temperature"] is None
    assert result["irradiance"] is None
    assert not any(source["fresh"] for source in result["sources"].values())


def test_initial_discomfort_cannot_worsen_relative_to_normal_controls():
    ctx = context(1)
    ctx.current_hvac_temperature_c = 18
    assert not comfort_valid(ctx, ClimateTrajectory((17,), (0,)), ClimateTrajectory((19,), (1,)), DEFAULT_OPTIONS)


def test_observation_ignores_forecast_points_after_its_period():
    from custom_components.ha_energy_planner.climate_learning import finish_observation

    end = NOW + timedelta(minutes=5)
    state = {
        "observation_started_at": NOW.isoformat(),
        "observation_until": end.isoformat(),
        "observation_prediction": {
            "qualified": True,
            "power_source_type": "measured",
            "baseline_powers_kw": [1, 100],
            "baseline_slots": [NOW.isoformat(), end.isoformat()],
        },
    }
    finish_observation(state, [row(NOW), row(end)], end)
    assert state["comparisons"][-1]["predicted_hvac_kwh"] == pytest.approx(1 / 12)


def test_simulator_reads_nonmatching_history_once(monkeypatch) -> None:
    from custom_components.ha_energy_planner import climate_learning

    ctx = context()
    model = simulation_model()
    outside_window = row(NOW - timedelta(days=7, hours=5))
    model["normal"].append(outside_window)
    original_instant = climate_learning.instant
    outside_reads = []

    def count_reads(value):
        if value == outside_window["at"]:
            outside_reads.append(value)
        return original_instant(value)

    monkeypatch.setattr(climate_learning, "instant", count_reads)
    actual = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert actual is not None
    assert len(outside_reads) == 1


def test_simulation_cache_is_independent_of_candidate_order(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module
    from custom_components.ha_energy_planner.climate_models import BaselinePrediction

    ctx = context(1)
    model = simulation_model()
    monkeypatch.setattr(
        module,
        "neighbours",
        lambda rows, sample, tz: BaselinePrediction(sample["temperature"] / 10, 3, 21, 1, 5, "heat", "heat"),
    )
    cache = {}
    ctx.current_hvac_temperature_c = 21.01
    first = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", cache=cache)
    ctx.current_hvac_temperature_c = 21.12
    second = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", cache=cache)
    fresh = simulate(ctx, model, DEFAULT_OPTIONS, mode="heat")
    assert second == fresh
    assert first.powers_kw == second.powers_kw == (2.1,)


def test_revalidation_integrates_persisted_phase_boundaries(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module
    from custom_components.ha_energy_planner.climate_models import BaselinePrediction

    ctx = context(4)
    model = simulation_model()
    for fit in model["physical"].values():
        fit["coefficients"] = [0, 0]
    monkeypatch.setattr(module, "neighbours", lambda *a: BaselinePrediction(1, 1, 21, 1, 5, "heat", "heat"))
    monkeypatch.setattr(module, "electrical_power", lambda *a: 2)
    schedule = {
        "identity": "id",
        "start": NOW.isoformat(),
        "stop": (NOW + timedelta(minutes=2)).isoformat(),
        "release": (NOW + timedelta(minutes=7)).isoformat(),
        "mode": "heat",
        "target": 22,
    }
    candidate = revalidate_schedule(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0}, model, schedule)
    assert candidate is not None
    assert candidate.trajectory.powers_kw == pytest.approx((0.8, 0.6, 1, 1))
    assert candidate.candidate_cost.hvac_kwh == pytest.approx(17 / 60)
    assert len(ctx.slots) == 4
    # A changed explicit arrival invalidates the old scheduled opportunity.
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=9)).isoformat()
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None
    ctx.climate_inputs.pop("arrival")
    schedule["stop"] = schedule["start"]
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None


def test_room_comfort_recovery_arrival_and_terminal_state():
    from custom_components.ha_energy_planner.climate_optimizer import recovery_valid

    ctx = context(2)
    ctx.climate_inputs["zones"] = {"climate.room": {"temperature": 18, "occupied": True, "low": 20, "high": 24}}
    baseline = ClimateTrajectory((21, 21), (1, 1), zones={"climate.room": (19, 20)})
    better = ClimateTrajectory((21, 21), (1, 1), zones={"climate.room": (19.5, 20.1)})
    worse = ClimateTrajectory((21, 21), (1, 1), zones={"climate.room": (18.5, 19)})
    assert comfort_valid(ctx, better, baseline, DEFAULT_OPTIONS)
    assert recovery_valid(better, baseline)
    assert not comfort_valid(ctx, worse, baseline, DEFAULT_OPTIONS)
    assert not recovery_valid(worse, baseline)
    assert not comfort_valid(ctx, ClimateTrajectory((21, 21), (1, 1)), baseline, DEFAULT_OPTIONS)
    assert not recovery_valid(better, ClimateTrajectory((21, 21), (1, 1)))
    ctx.occupancy_state = OccupancyState.AWAY
    ctx.climate_inputs["zones"]["climate.room"]["occupied"] = None
    ctx.climate_inputs["arrival"] = (NOW + timedelta(minutes=7)).isoformat()
    assert not comfort_valid(ctx, better, baseline, DEFAULT_OPTIONS)
    # Explicit room absence does not invent an occupied room.
    ctx.climate_inputs["zones"]["climate.room"]["occupied"] = False
    assert comfort_valid(ctx, better, baseline, DEFAULT_OPTIONS)


def test_negative_tariffs_require_both_demand_uncertainty_directions():
    from custom_components.ha_energy_planner.climate_optimizer import conservative_comparison

    ctx = context(1)
    ctx.slots[0].import_price = -1
    model = simulation_model()
    model["validation"]["heat"]["energy_error"] = 0.2
    baseline = ClimateTrajectory((21,), (1,))
    high = ClimateTrajectory((21,), (1.32,))
    low = ClimateTrajectory((21,), (0.88,))
    result = conservative_comparison(ctx, model, "heat", baseline, high, low, DEFAULT_OPTIONS)
    assert result is not None and result[0] < 0
    ctx.slots[0].import_price = 1
    assert conservative_comparison(ctx, model, "heat", baseline, high, low, DEFAULT_OPTIONS)[0] < 0


def test_zone_activation_is_predicted_only_during_owned_period(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module

    ctx = context(4)
    ctx.climate_zone_entities = ["climate.room"]
    ctx.climate_inputs["zones"] = {"climate.room": {"temperature": 21, "enabled": False}}
    model = simulation_model()
    model["rooms"] = {"climate.room": {"physical": model["physical"]}}
    states = []
    original = module.temperature_step

    def step(model, row, hours):
        states.append(row["zones"]["climate.room"]["enabled"])
        return original(model, row, hours)

    monkeypatch.setattr(module, "temperature_step", step)
    assert simulate(ctx, model, DEFAULT_OPTIONS, mode="heat", start=1, stop=2, release=3, target=22)
    assert states == [False, False, True, True, True, True, False, False]
    assert ctx.climate_inputs["zones"]["climate.room"]["enabled"] is False


def test_command_accepts_arrival_after_planned_early_release():
    from custom_components.ha_energy_planner.climate_runtime import command_rejection

    arrival = (NOW + timedelta(hours=2)).isoformat()
    sensor = SimpleNamespace(state=arrival, attributes={})
    data = {"hvac_arrival_entity": "sensor.arrival"}
    identity = climate_identity(data, DEFAULT_OPTIONS)
    desired = {
        "economic_policy_version": 1,
        "lifecycle_id": "one",
        "configuration_identity": identity,
        "arrival": arrival,
        "period_end": (NOW + timedelta(hours=1)).isoformat(),
    }
    state = {"identity": identity, "status": "active", "scheduled": {"lifecycle_id": "one"}}
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: sensor if entity == "sensor.arrival" else None))
    assert command_rejection(hass, data, DEFAULT_OPTIONS, state, desired, NOW) == "economic_climate_power_not_measured"


@pytest.mark.parametrize("count", [144, 288])
@pytest.mark.parametrize("ready_modes", [1, 2])
def test_default_horizon_search_covers_starts_and_targets_within_budget(count, ready_modes):
    from custom_components.ha_energy_planner.climate_optimizer import MAX_SEARCH_SLOT_EVALUATIONS, candidate_schedules

    lead, targets = 18, [21, 21.5, 22, 22.5, 23, 23.5, 24]
    schedules = candidate_schedules(count, lead, targets, MAX_SEARCH_SLOT_EVALUATIONS // (3 * count * ready_modes))
    assert schedules is not None and len(schedules) * 3 * count * ready_modes <= MAX_SEARCH_SLOT_EVALUATIONS
    assert {(start, target) for start, _, _, target in schedules} == {
        (start, target) for start in range(lead) for target in targets
    }
    assert any(stop - start > 1 for start, stop, _, _ in schedules)
    assert any(release == count - 1 for _, _, release, _ in schedules)
    assert candidate_schedules(count, lead, targets, 1) is None
    assert candidate_schedules(1, lead, targets, 10) == []


def test_dual_mode_twelve_hour_search_preserves_all_nine_supported_targets():
    from custom_components.ha_energy_planner.climate_optimizer import (
        MAX_SEARCH_SLOT_EVALUATIONS,
        candidate_schedules,
        supported_targets,
    )

    ctx = context(144)
    ctx.occupied_temperature_low_c, ctx.occupied_temperature_high_c = 20, 24
    ctx.climate_inputs["temperature_step"] = 0.5
    targets = supported_targets(ctx)
    assert targets == [20 + 0.5 * index for index in range(9)]
    schedules = candidate_schedules(144, 18, targets, MAX_SEARCH_SLOT_EVALUATIONS // (3 * 144 * 2))
    assert schedules is not None
    assert {(start, target) for start, _, _, target in schedules} == {
        (start, target) for start in range(18) for target in targets
    }
    assert len(schedules) * 3 * 144 * 2 <= MAX_SEARCH_SLOT_EVALUATIONS


def test_normal_history_pool_requires_absolute_timestamp():
    from custom_components.ha_energy_planner.climate_learning import normal_history_for_slot

    assert normal_history_for_slot([], {"at": "invalid"}, "UTC") == []


def test_indexed_normal_history_keeps_scan_order_at_midnight_and_dst():
    from custom_components.ha_energy_planner.climate_learning import NormalHistoryIndex, normal_history_for_slot

    zone = ZoneInfo("Australia/Melbourne")
    midnight = datetime(2026, 9, 14, 0, 5, tzinfo=zone)
    dst_end = datetime(2026, 4, 5, 3, 5, tzinfo=zone)
    first_fold = row(datetime(2026, 4, 5, 2, 30, tzinfo=zone, fold=0), power_kw=1)
    second_fold = row(datetime(2026, 4, 5, 2, 30, tzinfo=zone, fold=1), power_kw=2)
    wrap = row(datetime(2026, 9, 11, 22, 35, tzinfo=zone), mode="off", outdoor=15)
    age_cutoff = row(midnight - timedelta(days=60))
    duplicate = {**first_fold, "power_kw": 3}
    rows = [
        second_fold,
        row(datetime(2026, 9, 13, 22, 35, tzinfo=zone)),  # Sunday differs from the Monday query.
        wrap,
        row(datetime(2026, 9, 11, 22, 34, tzinfo=zone)),
        duplicate,
        row(midnight - timedelta(days=60, seconds=1)),
        first_fold,
        row(midnight, provenance="intervention"),
        age_cutoff,
        row(midnight - timedelta(days=7), occupied="away"),
        row(midnight - timedelta(days=7), mode="cool"),
        row(midnight - timedelta(days=7), outdoor=16),
        {**row(midnight - timedelta(days=7)), "at": "invalid"},
    ]

    index = NormalHistoryIndex(rows, zone.key)
    for sample, expected in ((row(midnight), [wrap, age_cutoff]), (row(dst_end), [second_fold, duplicate, first_fold])):
        scanned = normal_history_for_slot(rows, sample, zone.key)
        assert normal_history_for_slot(index, sample, zone.key) == scanned == expected
    assert normal_history_for_slot(index, {"at": "invalid"}, zone.key) == []


def test_candidate_target_uses_learned_normal_target_at_start(monkeypatch):
    from custom_components.ha_energy_planner import climate_optimizer as module

    ctx = context(4)
    targets = []

    def simulate_target(c, m, options, **kwargs):
        if "start" not in kwargs:
            return ClimateTrajectory((21,) * 4, (2,) * 4, normal_targets=(23,) * 4, active_modes=("heat",) * 4)
        targets.append(kwargs["target"])
        return ClimateTrajectory((21,) * 4, (1,) * 4)

    monkeypatch.setattr(module, "simulate", simulate_target)
    candidate, _ = optimise(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0}, simulation_model())
    assert candidate is not None and candidate.target == 23
    assert targets and min(targets) >= 23
    monkeypatch.setattr(
        module,
        "simulate",
        lambda *a, **kw: ClimateTrajectory((21,) * 4, (2,) * 4, normal_targets=(None,) * 4, active_modes=("heat",) * 4),
    )
    assert optimise(ctx, DEFAULT_OPTIONS, simulation_model())[1]["rejected"]["normal_target_missing"]


def test_date_only_helper_is_not_an_explicit_arrival_time():
    sensor = SimpleNamespace(
        state="2026-09-14",
        attributes={"timestamp": (NOW + timedelta(hours=1)).timestamp(), "has_date": True, "has_time": False},
    )
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: sensor))
    result = read_climate_inputs(
        hass, {"hvac_arrival_entity": "input_datetime.arrival"}, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=12), {}
    )
    assert result["arrival"] is None


def test_covered_twelve_hour_horizon_can_select_a_validated_candidate():
    ctx = context(144)
    ctx.slots[0].import_price = 0
    ctx.slots[1].import_price = 5
    model = simulation_model()
    model["normal"] = [
        row(
            NOW - timedelta(days=7 * day) + timedelta(minutes=minute),
            temperature=temperature,
            power_kw=max(0, (23 - temperature) * 0.3),
        )
        for day in (1, 2)
        for minute in range(-30, 751, 5)
        for temperature in (20, 21, 22, 23, 24)
    ]
    candidate, decision = optimise(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}, model)
    assert candidate is not None and candidate.conservative_saving > 0
    assert len(candidate.trajectory.powers_kw) == 144
    assert "search_work_limit" not in decision["rejected"]


def test_cent_tariffs_label_normalized_whole_currency():
    from custom_components.ha_energy_planner.const import CONF_AMBER_IMPORT_PRICE

    tariff = SimpleNamespace(state="30", attributes={"unit_of_measurement": "c/kWh"})
    hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda entity: tariff if entity == "sensor.price" else None),
        config=SimpleNamespace(currency="AUD"),
    )
    data = {CONF_AMBER_IMPORT_PRICE: "sensor.price"}
    assert read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})["currency"] == "AUD"
    tariff.attributes["currency"] = "USD"
    assert read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})["currency"] == "USD"
    del hass.config
    tariff.attributes.pop("currency")
    assert read_climate_inputs(hass, data, DEFAULT_OPTIONS, NOW, NOW + timedelta(hours=1), {})["currency"] is None


def test_targets_respect_fractional_comfort_and_device_lattice():
    from custom_components.ha_energy_planner.climate_optimizer import supported_targets

    ctx = context()
    ctx.occupied_temperature_low_c = 20.2
    ctx.occupied_temperature_high_c = 23.8
    ctx.climate_inputs.update(minimum_temperature=16, maximum_temperature=23, temperature_step=0.5)
    assert supported_targets(ctx) == [20.5, 21, 21.5, 22, 22.5, 23]
    ctx.climate_inputs["minimum_temperature"] = 25
    assert supported_targets(ctx) == []
    assert optimise(ctx, DEFAULT_OPTIONS, simulation_model())[1]["rejected"]["device_temperature_range_unsupported"]
    assert (
        simulate(ctx, simulation_model(), DEFAULT_OPTIONS, mode="heat", start=0, stop=1, release=2, target=22) is None
    )
    ctx.occupied_temperature_low_c = None
    assert supported_targets(ctx) == []


def test_coast_power_includes_thermostat_operation_at_supported_boundary():
    ctx = context(1)
    ctx.current_hvac_temperature_c = 20.4
    ctx.occupied_temperature_low_c = 20.2
    predicted = simulate(ctx, simulation_model(), DEFAULT_OPTIONS, mode="heat", start=0, stop=0, release=1)
    assert predicted is not None and predicted.powers_kw[0] > 0


@pytest.mark.parametrize(
    "ownership",
    [
        {"economic_policy_version": 1, "required_evidence_lost": "hvac_release_failed"},
        {"economic_policy_version": 2},
    ],
)
def test_economic_recovery_failures_release_before_any_new_command(ownership):
    ctx = context()
    ctx.climate_engine = {
        "status": "active",
        "model": simulation_model(),
        "scheduled": {"lifecycle_id": "old"},
        "modes": {"heat": {"ready": True}},
    }
    ctx.hvac_control = {
        **ownership,
        "mode": "heat",
        "phase": "preconditioning",
        "period_end": (NOW + timedelta(hours=1)).isoformat(),
    }
    actions = economic_actions(ctx, DEFAULT_OPTIONS, [])
    assert len(actions) == 1 and actions[0].kind == ActionKind.RELEASE_HVAC
    assert actions[0].desired_state["release_reason"] == "hvac_required_evidence_lost"
    assert "scheduled" not in ctx.climate_engine


@pytest.mark.parametrize(
    "declared,synthetic,effective,conflict",
    [
        ("auto", False, "unknown", False),
        ("measured", False, "measured", False),
        ("estimated", False, "estimated", False),
        ("auto", True, "estimated", False),
        ("measured", True, "estimated", True),
        ("estimated", True, "estimated", False),
    ],
)
def test_power_provenance_never_promotes_synthetic_watts(declared, synthetic, effective, conflict):
    from custom_components.ha_energy_planner.climate_inputs import power_provenance

    attrs = {"unit_of_measurement": "W", "state_class": "measurement"}
    if synthetic:
        attrs.update(integration="powercalc", calculation_mode="fixed")
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: SimpleNamespace(attributes=attrs)))
    result = power_provenance(hass, {"daikin_power_entity": "sensor.power", "hvac_power_source_type": declared})
    assert result["power_source_type"] == effective
    assert result["power_source_conflict"] is conflict
    hass.data = {"entity_registry": SimpleNamespace(async_get=lambda entity: SimpleNamespace(platform="powercalc"))}
    assert power_provenance(hass, {"daikin_power_entity": "sensor.power"})["power_source_type"] == "estimated"


def test_estimated_power_blocks_validation_without_suppressing_legacy():
    ctx = context()
    ctx.climate_inputs["power_source_type"] = "estimated"
    state = update_readiness({}, ready_model(), ctx, DEFAULT_OPTIONS)
    assert state["status"] == "learning"
    assert state["modes"]["heat"]["passes"] == 0
    assert "power_provenance_not_measured" in state["modes"]["heat"]["blockers"]
    assert "validation_not_qualified" in state["modes"]["heat"]["blockers"]
    assert "validation_expired" not in state["modes"]["heat"]["blockers"]
    rows = [row(NOW - timedelta(days=i), power_source_type="estimated") for i in range(20)]
    result = validate(rows, "heat", "UTC", 30)
    assert result.windows == 0 and result.rejected_windows["invalid_power_provenance"] == 20
    legacy = [SimpleNamespace(desired_state={"phase": "preconditioning", "period_end": NOW + timedelta(hours=1)})]
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "opportunities": 9,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
    }
    assert economic_actions(ctx, DEFAULT_OPTIONS, legacy) == legacy
    assert ctx.climate_engine["opportunities"] == 9
    assert not ctx.climate_decision["observation_eligible"]


def test_power_change_invalidates_models_without_rewriting_old_observations_or_ownership():
    ctx = context()
    state = observe({}, ctx, 20)
    ownership = {"phase": "peak_coast", "main_state": {"hvac_mode": "off", "target_temperature": 19}}
    ctx.hvac_control = deepcopy(ownership)
    ctx.created_at += timedelta(minutes=5)
    ctx.climate_inputs["power_source_type"] = "estimated"
    state.update(model=ready_model(), modes={"heat": {"ready": True}}, scheduled={"lifecycle_id": "old"})
    result = observe(state, ctx, 20)
    assert not result.get("model") and not result.get("modes") and not result.get("scheduled")
    assert result["observations"][0]["power_source_type"] == "measured"
    assert result["observations"][-1]["power_source_type"] == "estimated"
    assert ctx.hvac_control == ownership
    # Returning to measured must not revive evidence invalidated by the change.
    ctx.climate_inputs["power_source_type"] = "measured"
    ctx.created_at += timedelta(minutes=5)
    measured_again = observe(result, ctx, 20)
    retrained = train_climate(measured_again, "UTC", 30, ctx.created_at)
    assert retrained["normal"] == []
    assert retrained["validation"]["heat"]["windows"] == 0
    assert measured_again["observations"][0]["power_source_type"] == "measured"
    old = row()
    old.pop("power_source_type")
    assert validate([old], "heat", "UTC", 30).windows == 0
    assert validate_climate_config({"hvac_power_source_type": "inferred_watts"})


def test_economic_early_target_revalidates_real_coast_timestamp(monkeypatch):
    from custom_components.ha_energy_planner import climate_runtime as runtime

    ctx = context(12)
    ctx.current_hvac_temperature_c = 24
    ctx.hvac_control = {
        "economic_policy_version": 1,
        "main_state_committed": True,
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 24,
        "precondition_end": NOW + timedelta(minutes=15),
        "period_start": NOW + timedelta(minutes=15),
        "period_end": NOW + timedelta(minutes=45),
    }
    ctx.climate_engine = {
        "status": "active",
        "model": ready_model(),
        "modes": {"heat": {"ready": True}},
        "scheduled": {
            "mode": "heat",
            "start": (NOW - timedelta(minutes=25)).isoformat(),
            "stop": (NOW + timedelta(minutes=15)).isoformat(),
            "release": (NOW + timedelta(minutes=45)).isoformat(),
        },
    }
    stops = []

    def rejected_trajectory(context, options, model, scheduled):
        stops.append(scheduled["stop"])
        return None

    monkeypatch.setattr(runtime, "revalidate_schedule", rejected_trajectory)
    result = economic_actions(ctx, DEFAULT_OPTIONS, [])
    assert stops == [NOW.isoformat()]
    assert result[0].kind == ActionKind.RELEASE_HVAC
    assert result[0].desired_state["release_reason"] == "economic_revalidation_failed"


@pytest.mark.parametrize("source", ["estimated", "unknown", "expired_measured"])
def test_synthetic_or_retired_power_cannot_fit_economic_electrical_response(source):
    rows = physical_rows()
    for item in rows:
        item["zones"] = {"climate.room": {"temperature": item["temperature"], "humidity": 50}}
        item["power_source_type"] = "measured" if source == "expired_measured" else source
    state = {"identity": "id", "power_source_type": "measured", "observations": rows}
    if source == "expired_measured":
        state["power_evidence_after"] = NOW.isoformat()
    trained = train_climate(state, "UTC", 30, NOW)
    assert "heat" not in trained["physical"]
    assert "heat" not in trained["rooms"]["climate.room"]["physical"]
    assert trained["normal"] == []
    assert trained["validation"]["heat"]["windows"] == 0
    assert trained["humidity"]["ready"]  # Unrelated humidity history is retained.


def test_power_declaration_changes_retire_energy_evidence_without_erasing_unrelated_history():
    ctx = context()
    data = {"hvac_power_source_type": "auto"}
    ctx.climate_inputs.update(identity=climate_identity(data, DEFAULT_OPTIONS), power_source_type="unknown")
    state = observe({}, ctx, 20)
    state["observations"][0]["humidity"] = 50
    data["hvac_power_source_type"] = "measured"
    ctx.created_at += timedelta(minutes=5)
    ctx.climate_inputs.update(identity=climate_identity(data, DEFAULT_OPTIONS), power_source_type="measured")
    result = observe(state, ctx, 20)
    assert len(result["observations"]) == 2
    assert result["observations"][0]["humidity"] == 50
    assert result["observations"][0]["power_source_type"] == "unknown"
    assert result["power_evidence_after"] == ctx.created_at.isoformat()


def test_learning_era_counter_does_not_withhold_first_validated_opportunity():
    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    ctx.climate_engine = {
        "status": "active",
        "ever_active": True,
        "model": simulation_model(),
        "modes": {"heat": {"ready": True}},
        "opportunities": 9,
        "observation_date": NOW.date().isoformat(),
    }
    actions = economic_actions(ctx, {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01}, [])
    assert actions and not ctx.climate_decision["observing"]
    assert ctx.climate_engine["opportunities"] == 1
    assert ctx.climate_engine["observation_cadence_version"] == 1


@pytest.mark.parametrize(
    ("interval", "base", "maximum", "expected"),
    [
        (5, 90, 180, 36),
        (25, 90, 180, 7),
        (30, 90, 175, 5),
        (60, 30, 30, 0),
        (5, 240, 240, 48),
        (5, 360, 360, 72),
    ],
)
def test_economic_candidates_use_shared_learned_lead_limit(monkeypatch, interval, base, maximum, expected):
    ctx = context()
    ctx.climate_inputs["thermal_model"] = {
        "model_version": 3,
        "learning_enabled": True,
        "sources": {
            "head": {
                "buckets": {
                    "heat": {
                        "count": 12,
                        "minutes": 60,
                        "last_at": NOW.isoformat(),
                        "rate_c_per_hour": 1,
                    }
                }
            }
        },
    }
    leads = []

    def capture_slots(count, lead, targets, limit):
        leads.append(lead)
        return None  # Stop after recording the bounded search interface.

    monkeypatch.setattr("custom_components.ha_energy_planner.climate_optimizer.candidate_schedules", capture_slots)
    options = {
        **DEFAULT_OPTIONS,
        "planning_interval_minutes": interval,
        "hvac_precondition_lead_minutes": base,
        "hvac_precondition_max_lead_minutes": maximum,
    }
    _, decision = optimise(ctx, options, simulation_model())
    assert leads == [expected]
    assert decision["thermal_timing"]["heat"]["effective_lead_minutes"] == maximum


@pytest.mark.parametrize("mode", ["heat", "cool"])
def test_review_economic_room_opposite_boundary_blocks_new_and_retained_candidates(monkeypatch, mode):
    ctx = context()
    ctx.climate_inputs["zones"] = {
        "climate.room": {
            "temperature_entity": "sensor.room",
            "temperature": 25 if mode == "heat" else 19,
        }
    }
    model = simulation_model()
    model["rooms"] = {"climate.room": {}}
    model["validation"] = {mode: {"blockers": []}}

    def unexpected_simulation(*args, **kwargs):
        pytest.fail("Unsafe room must be rejected before simulation or acquiring control")

    monkeypatch.setattr("custom_components.ha_energy_planner.climate_optimizer.simulate", unexpected_simulation)
    candidate, decision = optimise(ctx, DEFAULT_OPTIONS, model)
    assert candidate is None and decision["rejected"]["zone_comfort_boundary"] == 1
    scheduled = {
        "start": NOW.isoformat(),
        "stop": (NOW + timedelta(minutes=5)).isoformat(),
        "release": (NOW + timedelta(minutes=15)).isoformat(),
        "identity": "id",
        "mode": mode,
    }
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, scheduled) is None


def test_second_review_economic_lead_does_not_use_a_distant_deadline(monkeypatch):
    ctx = context(145)
    ctx.current_hvac_temperature_c = 19
    ctx.climate_inputs["thermal_model"] = {
        "model_version": 3,
        "learning_enabled": True,
        "sources": {
            "head": {
                "buckets": {
                    name: {"count": 12, "minutes": 60, "last_at": NOW.isoformat(), "rate_c_per_hour": value}
                    for name, value in [("heat", 2), ("passive", 1)]
                }
            }
        },
    }
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.simulate",
        lambda *a, **k: ClimateTrajectory((21,) * 145, (1,) * 145),
    )
    leads = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.candidate_schedules",
        lambda count, lead, targets, limit: leads.append(lead),
    )
    optimise(ctx, DEFAULT_OPTIONS, simulation_model())
    assert leads[0] * 5 >= 120  # An opportunity three hours away needs 120 minutes, even with a 12-hour horizon.


def test_second_review_economic_candidates_enforce_their_own_lead_and_report_actual_run(monkeypatch):
    ctx = context(145)
    ctx.current_hvac_temperature_c = 19
    ctx.climate_inputs["thermal_model"] = {
        "model_version": 3,
        "learning_enabled": True,
        "sources": {
            "head": {
                "buckets": {
                    name: {"count": 12, "minutes": 60, "last_at": NOW.isoformat(), "rate_c_per_hour": value}
                    for name, value in [("heat", 2), ("passive", 1)]
                }
            }
        },
    }
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.simulate",
        lambda *a, **k: ClimateTrajectory(
            (21,) * 145, ((1 if k.get("start", -1) < 0 else 0),) * 145, active_modes=("heat",) * 145
        ),
    )
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.candidate_schedules",
        lambda *a: [(7, 36, 100, 24), (12, 36, 100, 24)],
    )
    candidate, decision = optimise(ctx, DEFAULT_OPTIONS, simulation_model())
    assert candidate is not None and candidate.start == 12
    assert decision["rejected"]["adaptive_lead_limit"] == 1
    assert decision["thermal_timing"]["heat"]["available_run_minutes"] == 120
    assert not decision["thermal_timing"]["heat"]["partial_preconditioning"]


def test_economic_search_counts_split_slots_by_elapsed_lead_time(monkeypatch):
    from custom_components.ha_energy_planner.climate_models import ClimateTrajectory

    ctx = context(count=50)
    ctx.created_at = NOW + timedelta(minutes=3)
    ctx.slots[0].valid_at = ctx.created_at
    for i, slot in enumerate(ctx.slots):
        slot.end_at = ctx.slots[i + 1].valid_at if i + 1 < len(ctx.slots) else slot.valid_at + timedelta(minutes=5)
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.simulate",
        lambda *args, **kw: ClimateTrajectory((21,) * 50, (0.4,) * 50),
    )
    captured = []
    monkeypatch.setattr(
        "custom_components.ha_energy_planner.climate_optimizer.candidate_schedules",
        lambda count, lead, targets, limit: captured.append(lead),
    )
    optimise(ctx, {**DEFAULT_OPTIONS, "planning_interval_minutes": 15}, simulation_model())
    assert captured == [18]  # Eighteen native five-minute intervals, not six nominal slots.


def _economic_timing_cycle():
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    options = {
        **DEFAULT_OPTIONS,
        "planner_enabled": True,
        "dry_run": False,
        "climate_control_enabled": True,
        "hvac_minimum_saving": 0.01,
    }
    ctx = context(6)
    for index, slot in enumerate(ctx.slots):
        slot.import_price = 5 if index else 0
    identity = climate_identity({}, options)
    ctx.climate_inputs["identity"] = identity
    ctx.climate_engine = {
        "identity": identity,
        "status": "active",
        "ever_active": True,
        "model": {**simulation_model(), "identity": identity},
        "modes": {"heat": {"ready": True}},
    }
    plan = DryRunPlanner(options).create_plan(ctx)
    preparation = next(a for a in plan.actions if a.desired_state.get("phase") == "preconditioning")
    return ctx, options, preparation


@pytest.mark.parametrize("owned", [False, True])
def test_timing_off_retires_economic_command_without_erasing_learning(owned):
    from custom_components.ha_energy_planner.climate_runtime import command_rejection
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    ctx, options, preparation = _economic_timing_cycle()
    ctx.created_at = preparation.execute_not_before
    ctx.slots = [slot for slot in ctx.slots if slot.valid_at >= ctx.created_at]
    if owned:
        ctx.hvac_control = {**preparation.desired_state, "main_state_committed": True}
    original = deepcopy(ctx.climate_engine)
    off = {**options, "hvac_precondition_lead_minutes": 0, "precondition_resume_lead_minutes": 90}
    assert climate_identity({}, off) == original["identity"]
    assert revalidate_schedule(ctx, off, original["model"], original["scheduled"]) is None
    for edited in (off, {**options, "hvac_precondition_lead_minutes": 30}):
        assert command_rejection(None, {}, edited, original, preparation.desired_state, ctx.created_at) == (
            "economic_climate_schedule_superseded"
        )
    actions = DryRunPlanner(off).create_plan(ctx).actions
    assert [a.kind for a in actions] == ([ActionKind.RELEASE_HVAC] if owned else [])
    assert "scheduled" not in ctx.climate_engine
    assert ctx.climate_engine["model"] == original["model"]


def test_changed_enabled_timing_replaces_old_queued_schedule():
    ctx, options, _ = _economic_timing_cycle()
    edited = {**options, "hvac_precondition_lead_minutes": 30}
    original = deepcopy(ctx.climate_engine)
    assert revalidate_schedule(ctx, edited, original["model"], original["scheduled"]) is None
    assert economic_actions(ctx, edited, [])[0].kind == ActionKind.SET_HVAC
    assert ctx.climate_engine["scheduled"]["timing_policy"]["hvac_precondition_lead_minutes"] == 30
    assert ctx.climate_engine["model"] == original["model"]


def test_queued_economic_coast_requires_confirmed_preparation_for_same_cycle():
    from test_executor import FakeStore, _arm_store

    from custom_components.ha_energy_planner.executor import Executor
    from custom_components.ha_energy_planner.hvac_adapter import HVACCommandResult
    from custom_components.ha_energy_planner.hvac_control import HVACOwnershipTransaction
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    ctx, options, preparation = _economic_timing_cycle()
    plan = DryRunPlanner(options).create_plan(ctx)
    coast = next(a for a in plan.actions if a.desired_state.get("phase") == "peak_coast")
    now = coast.execute_not_before + timedelta(seconds=1)
    assert preparation.execute_not_after < now < coast.execute_not_after
    store = FakeStore()
    store.data["climate_engine"] = ctx.climate_engine
    executor = Executor(store, options=options)
    _arm_store(store, executor)
    reason = "economic_climate_preparation_unconfirmed"
    assert executor._control_rejection_reason(coast, now) == reason
    takeover = HVACOwnershipTransaction({}, preparation.execute_not_before)
    pending = takeover.prepare(preparation.desired_state, {}, {}, {"hvac_mode": "heat"})
    store.data["ownership"] = pending
    assert executor._control_rejection_reason(coast, now) == reason
    confirmed = takeover.complete(
        HVACCommandResult(True, "applied", {}, {}, {}, command_sent=True),
        pending,
        preparation.desired_state,
        main_state_superseded=False,
        superseded_zone_entity_ids=set(),
    )
    assert confirmed is not None
    store.data["ownership"] = confirmed
    assert executor._control_rejection_reason(coast, now) is None
    # The next transaction retains confirmation while persisting its own provisional snapshot.
    store.data["ownership"] = HVACOwnershipTransaction(confirmed, now).prepare(coast.desired_state, {}, {}, {})
    assert executor._control_rejection_reason(coast, now) is None
    store.data["ownership"]["hvac_control"]["lifecycle_id"] = "other"
    assert executor._control_rejection_reason(coast, now) == reason
    coast.desired_state.pop("economic_policy_version")
    assert executor._control_rejection_reason(coast, now) is None


def test_missed_unowned_preparation_does_not_restart_during_its_coast():
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    ctx, options, preparation = _economic_timing_cycle()
    scheduled = ctx.climate_engine["scheduled"]
    stop, release = (instant(scheduled[field]) for field in ("stop", "release"))
    planner = DryRunPlanner(options)
    ctx.created_at = stop
    assert revalidate_schedule(ctx, options, ctx.climate_engine["model"], scheduled) is None
    slots = list(ctx.slots)
    for when in (stop, release - timedelta(minutes=5)):
        ctx.created_at = when
        ctx.slots = [slot for slot in slots if slot.valid_at >= when]
        assert not planner.create_plan(ctx).actions
        assert "scheduled" not in ctx.climate_engine
        assert ctx.climate_engine["missed_coast"] == {"release": scheduled["release"], "mode": "heat"}
    assert preparation.execute_not_after <= stop
    ctx.created_at = release
    assert revalidate_schedule(ctx, options, ctx.climate_engine["model"], scheduled) is None
    ctx.slots = [slot for slot in slots if slot.valid_at >= release]
    planner.create_plan(ctx)
    assert "missed_coast" not in ctx.climate_engine


@pytest.mark.parametrize("mode", ["heat", "cool"])
def test_missed_coast_allows_later_or_opposite_candidates(mode):
    ctx = context()
    for index, slot in enumerate(ctx.slots):
        slot.import_price = 5 if index else 0
    count = 1 if mode == "heat" else 6
    cutoff = NOW + timedelta(minutes=count * 5)
    candidate, decision = optimise(
        ctx,
        {**DEFAULT_OPTIONS, "hvac_minimum_saving": 0.01},
        simulation_model(),
        missed_coast={"release": cutoff.isoformat(), "mode": mode},
    )
    assert candidate is not None
    assert bool(decision["rejected"].get("missed_preparation_window")) == (mode == "heat")
    assert ctx.slots[candidate.start].valid_at >= cutoff if mode == "heat" else candidate.start < count


def _head_rates(mode, active, drift):
    return {
        "sources": {
            "head": {
                "buckets": {
                    name: {"count": 12, "minutes": 60, "last_at": NOW.isoformat(), "rate_c_per_hour": rate}
                    for name, rate in [(mode, active), ("passive", drift)]
                }
            }
        }
    }


def _preparation_context(mode):
    ctx = context(12)
    ctx.current_hvac_mode = mode
    model = simulation_model()
    if mode == "cool":
        model["physical"]["cool"] = {**model["physical"]["heat"], "coefficients": [0.05, -1.5]}
        model["validation"]["cool"] = model["validation"]["heat"]
        for record in model["normal"]:
            record.update(mode="cool", outdoor=32)
        for slot in ctx.slots:
            slot.outdoor_temperature_forecast_c = 32
    ctx.climate_engine = {"model": model, "modes": {mode: {"ready": True}}}
    return ctx


@pytest.mark.parametrize("mode,deep", [("heat", 24), ("cool", 20)])
def test_ai_preparation_compares_real_trajectories(mode, deep):
    from custom_components.ha_energy_planner.ai_schedule import instructions

    ctx = _preparation_context(mode)
    for slot in ctx.slots[:6]:
        slot.import_price = -0.1
    ctx.climate_inputs["thermal_model"] = _head_rates(mode, 2, 0.5 if mode == "cool" else -0.5)
    message = instructions(ctx, DEFAULT_OPTIONS, {mode: "climate"})
    assert "thermal storage" in message
    climate = request_snapshot(message)["climate"]
    peak = climate["preconditioning"][mode]
    assert peak["peak_start"] == (NOW + timedelta(minutes=30)).isoformat()
    assert peak["peak_end"] == (NOW + timedelta(hours=1)).isoformat()
    assert peak["timing_limited"] is False
    assert peak["deep"]["target_c"] == deep
    shallow = peak["shallow"]["target_c"]
    assert 20 < shallow < 21 if mode == "cool" else 21 < shallow < 24
    assert peak["required_minutes_exceed_window"] is (mode == "heat")
    assert peak["deep"]["peak_hvac_kwh"] >= 0
    assert peak["deep"]["zones"][0]["coast_minutes_in_peak"] == 30
    for case in ("normal", "deep", "shallow"):
        room = peak[case]["zones"][0]
        assert room["peak_start_c"] != room["peak_end_c"]
        assert isinstance(peak[case]["saving_vs_normal"], float)
    assert climate["learned"][mode]["zones"][0]["required_minutes"] == (30 if mode == "cool" else 90)


@pytest.mark.parametrize("mode,initial,final,target,hit", [("cool", 24, 22, 21, False), ("heat", 20, 23, 23, True)])
def test_ai_preparation_feedback_uses_observed_room_not_equipment(mode, initial, final, target, hit):
    from custom_components.ha_energy_planner.ai_schedule import instructions

    ctx = context()
    ctx.current_hvac_mode = mode
    ctx.hvac_control = {
        "main_state_committed": True,
        "phase": "preconditioning",
        "mode": mode,
        "precondition_target": 20 if mode == "cool" else 24,
    }
    entity = "climate.private"
    state = {}
    for minutes, temp in [(0, initial), (5, initial), (10, final)]:
        ctx.created_at = NOW + timedelta(minutes=minutes)
        if minutes == 10:
            ctx.hvac_control = {}
        ctx.climate_inputs["zones"] = {
            entity: {
                "temperature": temp,
                "low": 21,
                "high": 23,
                "temperature_source": {"updated_at": ctx.created_at.isoformat()},
            }
        }
        state = observe(state, ctx, 20)
    ctx.climate_engine = state
    payload = instructions(ctx, DEFAULT_OPTIONS, {mode: "climate"})
    assert entity not in payload
    report = request_snapshot(payload)["climate"]["last_preparation"]
    assert report["mode"] == mode
    assert report["observed_minutes"] == 10
    assert report["zones"] == [
        {"start_c": initial, "end_c": final, "target_c": target, "change_c": final - initial, "reached": hit}
    ]
    ctx.created_at += timedelta(days=8)
    assert (
        request_snapshot(instructions(ctx, DEFAULT_OPTIONS, {mode: "climate"}))["climate"]["last_preparation"] is None
    )


def test_ai_preparation_partial_data_and_short_price_spikes():
    from custom_components.ha_energy_planner.ai_climate import compare_and_adjust_timing, price_window

    ctx = context(12)
    ctx.climate_engine = {"model": simulation_model()}
    for slot, price in zip(ctx.slots, [0, 1, 0, 0, 0, 0, 0, 0.5, 0.5, 0, 0, 0], strict=True):
        slot.import_price = price
    room = {"required_minutes": 15, "passive_drift_c_per_hour": None}

    def compare():
        peak = price_window(ctx, DEFAULT_OPTIONS)
        return compare_and_adjust_timing(ctx, DEFAULT_OPTIONS, "heat", [24, 22, 20], peak, {"head": room})

    result = compare()
    assert result["peak_end"] == ctx.slots[9].valid_at.isoformat()
    assert result["prepare_from"] == ctx.slots[2].valid_at.isoformat()
    assert result["normal"]["zones"][0]["coast_minutes_in_peak"] is None
    room["passive_drift_c_per_hour"] = 0
    assert compare()["deep"]["zones"][0]["coast_minutes_in_peak"] == 10
    ctx.occupied_temperature_high_c = 20.1
    assert compare()["normal"]["zones"][0]["coast_minutes_in_peak"] == 0
    ctx.occupied_temperature_high_c = 24
    ctx.slots[0].outdoor_temperature_forecast_c = None
    assert compare() is None
    ctx.slots[0].outdoor_temperature_forecast_c = 10
    ctx.climate_engine["model"]["normal"] = [
        {**entry, "power_kw": 0} for entry in ctx.climate_engine["model"]["normal"]
    ]
    partial = compare()
    assert partial["normal"]["saving_vs_normal"] == 0
    assert partial["deep_unavailable"] == "trajectory_or_cost_unavailable"


def test_ai_preparation_feedback_requires_continuous_confirmed_measurements():
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    rows = [
        row(NOW - timedelta(minutes=10)),
        row(NOW - timedelta(minutes=5), provenance="planner", preparation_target_c=23),
        row(NOW, temperature=22, provenance="washout"),
    ]
    for sample in rows:
        sample["sampled_at"] = sample["head_reported_at"] = sample["at"]
    ctx.climate_engine["observations"] = rows
    assert last_preparation(ctx)["zones"][0]["change_c"] == 1
    rows[-2]["sampled_at"] = (NOW - timedelta(seconds=1)).isoformat()
    assert last_preparation(ctx)["observed_minutes"] == 0.02
    rows[-1]["head_reported_at"] = rows[-2]["at"]
    assert last_preparation(ctx) is None
    rows[-1]["head_reported_at"] = rows[-1]["at"]
    rows[-1]["temperature"] = None
    assert last_preparation(ctx) is None
    rows[-2]["at"] = (NOW - timedelta(minutes=15)).isoformat()
    assert last_preparation(ctx) is None
    rows[-2]["provenance"] = "manual"
    assert last_preparation(ctx) is None


def test_ai_preparation_accounts_for_drift_to_deadline_and_device_steps() -> None:
    from custom_components.ha_energy_planner.ai_schedule import instructions

    ctx = context(40)
    ctx.occupied_temperature_low_c = 19.8
    ctx.slots[36].import_price = 0.7
    ctx.climate_inputs["thermal_model"] = _head_rates("cool", 2, 0.5)
    data = request_snapshot(instructions(ctx, DEFAULT_OPTIONS, {"cool": "climate"}))
    room = data["climate"]["learned"]["cool"]["zones"][0]
    assert room["target"] == 20
    assert (room["low_c"], room["high_c"]) == (19.8, 24)
    assert room["required_minutes"] == 60


def test_ai_preparation_declining_prices_and_missing_intervals() -> None:
    from custom_components.ha_energy_planner.ai_climate import PriceWindow, price_window

    ctx = context(9)
    for slot, price in zip(ctx.slots, [0.13, 0.12, 0.11, 0.10, 0.09, 0.40, None, None, None], strict=True):
        slot.import_price = price
    assert price_window(ctx, DEFAULT_OPTIONS) == PriceWindow(0, 5, 6)
    ctx.slots[2].end_at = ctx.slots[3].valid_at - timedelta(minutes=1)
    assert price_window(ctx, DEFAULT_OPTIONS) is None


def _observe_head(state, ctx):
    ctx.climate_inputs["head_reported_at"] = ctx.created_at.isoformat()
    return observe(state, ctx, 20)


def test_ai_preparation_same_bucket_release_waits_for_next_reading() -> None:
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.hvac_control = {
        "main_state_committed": True,
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 23,
    }
    state = _observe_head({}, ctx)
    ctx.created_at += timedelta(minutes=5)
    ctx.current_hvac_temperature_c = 22
    state = _observe_head(state, ctx)
    ctx.created_at += timedelta(minutes=1)
    ctx.hvac_control = {}
    ctx.climate_engine = observe(state, ctx, 20)
    assert last_preparation(ctx) is None
    ctx.created_at += timedelta(minutes=4)
    ctx.current_hvac_temperature_c = 23
    ctx.climate_engine = _observe_head(ctx.climate_engine, ctx)
    assert last_preparation(ctx)["zones"][0]["reached"] is True


def test_ai_preparation_resolves_compensated_zones_before_comparing() -> None:
    from custom_components.ha_energy_planner.ai_climate import compare_and_adjust_timing, price_window

    ctx = _preparation_context("cool")
    model = ctx.climate_engine["model"]
    for i, slot in enumerate(ctx.slots):
        slot.import_price = 0.1 if i < 6 else 0.6
    pairs = {"switch.main": "climate.main", "switch.bed": "climate.bed"}
    ctx.climate_inputs["zone_topology"] = {"supported": True, "pairs": pairs, "safe_open_sets": [list(pairs)]}
    ctx.climate_inputs["zones"] = {
        key: {
            "temperature": 23,
            "temperature_entity": key,
            "low": low,
            "high": 24,
            "temperature_source": {"fresh": True},
            "cooling_equipment_offset_c": offset,
        }
        for key, low, offset in [("switch.main", 19, -1), ("switch.bed", 21, 0)]
    }
    model["rooms"] = {key: {"physical": model["physical"]} for key in pairs}
    options = {**DEFAULT_OPTIONS, "hvac_minimum_saving": 1}
    evidence = {key: {"required_minutes": 25, "passive_drift_c_per_hour": 0.5} for key in reversed(pairs)}

    def compare():
        return compare_and_adjust_timing(ctx, options, "cool", [20, 21, 22], price_window(ctx, options), evidence)

    result = compare()
    assert result["deep"]["equipment_target_c"] == 19
    assert not result["deep"]["meets_minimum_saving"]
    assert result["shallow"] is None
    assert result["shallow_unavailable"] == "same_equipment_target"
    ctx.climate_inputs["zone_topology"]["safe_open_sets"] = []
    assert compare()["deep_unavailable"] == "blocked"
    ctx.climate_inputs["zone_topology"]["safe_open_sets"] = [list(pairs)]
    for room in ctx.climate_inputs["zones"].values():
        room.pop("low")
        room.update(temperature=20.5, cooling_equipment_offset_c=0)
    partial = compare()
    assert partial["deep"]["equipment_target_c"] == 20
    assert partial["shallow_unavailable"] == "complete"

    from custom_components.ha_energy_planner.ai_schedule import instructions

    main, bed = ctx.climate_inputs["zones"].values()
    main.update(low=21, cooling_equipment_offset_c=-1, temperature=23)
    bed.update(temperature=23)
    assert compare()["shallow_unavailable"] == "zone_setpoint_difference_unpriced"
    model["physical"]["cool"]["coefficients"] = [0.05, 0]
    bed.update(temperature=20)
    options["hvac_precondition_lead_minutes"] = 25
    ctx.climate_inputs["zone_topology"]["safe_open_sets"].append(["switch.main"])
    climate = request_snapshot(instructions(ctx, options, {"cool": "climate"}))["climate"]
    assert climate["preconditioning"]["cool"]["airflow_changed"]
    assert climate["preconditioning"]["cool"]["shallow_unavailable"] == "zone_subset_economic_model_unvalidated"
    assert all(room["required_minutes"] is None for room in climate["learned"]["cool"]["zones"])
    bed.update(temperature=21)
    shallow_change = compare()
    assert "airflow_changed" not in shallow_change
    assert shallow_change["shallow_unavailable"] == "zone_setpoint_difference_unpriced"


@pytest.mark.parametrize(
    "mode,room,target,expected",
    [
        ("cool", {"high": 22}, 23, 22),
        ("heat", {"low": 23}, 22, 23),
    ],
)
def test_room_feedback_clamps_one_sided_limits(mode, room, target, expected):
    from custom_components.ha_energy_planner.ai_climate import target_timing
    from custom_components.ha_energy_planner.zone_temperature import room_progress

    assert room_progress(mode, 22.5, room, target) == (expected, False)
    ctx = context()
    ctx.climate_inputs["zones"] = {"room": {**room, "temperature": 22.5}}
    assert target_timing(ctx, DEFAULT_OPTIONS, mode, target, 30)["zones"]["room"]["target"] == expected


@pytest.mark.parametrize("phase", ["pre_peak_coast", "peak_coast"])
def test_preparation_ends_at_confirmed_coast(phase):
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.hvac_control = {"phase": "preconditioning", "mode": "heat", "precondition_target": 23}
    state = _observe_head({}, ctx)
    assert "preparation_target_c" not in state["observations"][-1]
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control.update(main_state_committed=True, pending_restore=True)
    state = _observe_head(state, ctx)
    assert "preparation_target_c" not in state["observations"][-1]
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control["pending_restore"] = False
    state = _observe_head(state, ctx)
    ctx.created_at += timedelta(minutes=5)
    ctx.hvac_control["phase"] = phase
    ctx.hvac_control["phase_started_at"] = ctx.created_at.isoformat()
    ctx.current_hvac_temperature_c = 23
    ctx.current_hvac_mode = "off"
    state = _observe_head(state, ctx)
    ctx.created_at += timedelta(minutes=5)
    ctx.current_hvac_temperature_c = 22
    ctx.hvac_control = {}
    ctx.climate_engine = _observe_head(state, ctx)
    feedback = last_preparation(ctx)
    assert feedback["observed_minutes"] == 5
    assert feedback["zones"][0]["reached"] is True


def test_fixed_setting_isolates_completed_room():
    ctx = _preparation_context("cool")
    model = ctx.climate_engine["model"]
    ctx.climate_zone_entities = ["switch.main", "switch.bed"]
    ctx.climate_inputs["zones"] = {
        "switch.main": {"temperature": 23},
        "climate.bed": {"temperature": 21, "enabled": True},
    }
    model["rooms"] = {key: {"physical": model["physical"]} for key in ctx.climate_inputs["zones"]}
    setting = ClimateSetting.from_intent(
        "cool",
        20,
        {
            "pairs": {"switch.main": "climate.main", "switch.bed": "climate.bed"},
            "power": {"switch.main": "on", "switch.bed": "off"},
        },
    )
    trajectory = simulate(ctx, model, DEFAULT_OPTIONS, mode="cool", fixed_windows={0: setting})
    assert trajectory.zones["switch.main"][0] < 23
    assert trajectory.zones["climate.bed"][0] > 21

    assert (
        climate_optimizer.revalidate_fixed_windows(
            ctx,
            DEFAULT_OPTIONS,
            model,
            {0: replace(setting, requested_target=20)},
        )
        is None
    )


def test_preparation_examples_require_dispatch_margin_recovery_and_free_control():
    from custom_components.ha_energy_planner.ai_climate import compare_and_adjust_timing, price_window

    ctx = _preparation_context("cool")
    for slot in ctx.slots[:6]:
        slot.import_price = 0.1
    peak = price_window(ctx, DEFAULT_OPTIONS)

    def compare():
        return compare_and_adjust_timing(
            ctx,
            DEFAULT_OPTIONS,
            "cool",
            [20, 21],
            peak,
            {"head": {"required_minutes": 10, "passive_drift_c_per_hour": None}},
        )

    assert compare()["prepare_from"] == ctx.slots[1].valid_at.isoformat()
    ctx.current_hvac_mode = "heat"
    assert compare() is None
    ctx.current_hvac_mode = "cool"
    ctx.hvac_control = {"released_until": (NOW + timedelta(minutes=10)).isoformat()}
    assert price_window(ctx, DEFAULT_OPTIONS) is None
    ctx.hvac_control = {}
    ctx.ev_evidence["ai_owned_until"] = {"battery": NOW.isoformat()}
    assert compare() is None
    ctx.ev_evidence.clear()
    ctx.hvac_control = {"phase": "preconditioning"}
    assert compare() is None
    ctx.hvac_control = {}
    ctx.created_at += timedelta(minutes=10)
    assert price_window(ctx, DEFAULT_OPTIONS) is None
    ctx.created_at = NOW
    ctx.slots = ctx.slots[:7]
    peak = price_window(ctx, DEFAULT_OPTIONS)
    assert compare() is None


def test_skip_short_peak_and_compare_only_supported_target():
    from custom_components.ha_energy_planner.ai_climate import compare_and_adjust_timing, price_window

    ctx = _preparation_context("cool")
    for index, slot in enumerate(ctx.slots):
        slot.import_price = 0.6 if index == 4 else 1 if index >= 7 else 0.1
    peak = price_window(ctx, DEFAULT_OPTIONS)
    assert peak.peak_start == 7
    result = compare_and_adjust_timing(
        ctx, DEFAULT_OPTIONS, "cool", [20], peak, {"head": {"required_minutes": 10, "passive_drift_c_per_hour": None}}
    )
    assert result["deep"]["target_c"] == 20
    assert result["shallow_unavailable"] == "single_supported_target"
    limited = compare_and_adjust_timing(
        ctx, DEFAULT_OPTIONS, "cool", [20], peak, {"head": {"required_minutes": None, "passive_drift_c_per_hour": None}}
    )
    assert limited["timing_limited"] is True


def test_future_preparation_uses_projected_room_readings():
    from custom_components.ha_energy_planner.ai_climate import preparation_context

    ctx = _preparation_context("cool")
    ctx.climate_inputs["zone_topology"] = {"supported": True}
    ctx.climate_inputs["zones"] = {"room": {"temperature": 20}}
    assert preparation_context(ctx, DEFAULT_OPTIONS, "cool", 2) is None
    model = ctx.climate_engine["model"]
    model["rooms"] = {"room": {"physical": model["physical"]}}
    model["physical"]["cool"]["coefficients"] = [0.05, 0]
    projected = preparation_context(ctx, DEFAULT_OPTIONS, "cool", 2)
    assert projected.created_at == ctx.slots[2].valid_at
    assert projected.climate_inputs["zones"]["room"]["temperature"] > 20
    assert ctx.climate_inputs["zones"]["room"]["temperature"] == 20


def test_mixed_mode_baseline_follows_first_window_in_standby():
    ctx = context()
    ctx.current_hvac_mode = "off"
    fixed = {4: ClimateSetting("cool", 20), 1: ClimateSetting("heat", 24)}
    assert climate_optimizer.baseline_mode(ctx, fixed, "cool") == "heat"


def test_cached_release_can_be_completed_by_fresh_report_in_same_bucket():
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.hvac_control = {
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 23,
        "main_state_committed": True,
    }
    state = _observe_head({}, ctx)
    ctx.created_at += timedelta(minutes=6)
    ctx.hvac_control = {}
    ctx.climate_inputs["head_reported_at"] = (NOW + timedelta(minutes=5)).isoformat()
    ctx.climate_engine = observe(state, ctx, 20)
    assert last_preparation(ctx) is None
    ctx.created_at += timedelta(seconds=30)
    ctx.current_hvac_temperature_c = 23
    ctx.climate_engine = _observe_head(ctx.climate_engine, ctx)
    assert last_preparation(ctx)["observed_minutes"] == 6.5
    assert last_preparation(ctx)["zones"][0]["reached"]


def test_fresh_reports_complete_cached_preparation_and_coast():
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.hvac_control = {
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 23,
        "main_state_committed": True,
    }
    state = observe({}, ctx, 20)
    ctx.created_at += timedelta(minutes=1)
    state = _observe_head(state, ctx)
    ctx.created_at += timedelta(minutes=2)
    ctx.current_hvac_temperature_c = 22
    state = _observe_head(state, ctx)
    ctx.created_at += timedelta(minutes=2)
    ctx.hvac_control["phase"] = "peak_coast"
    state = observe(state, ctx, 20)
    ctx.created_at += timedelta(minutes=1)
    ctx.current_hvac_temperature_c = 23
    ctx.climate_engine = _observe_head(state, ctx)
    assert last_preparation(ctx)["observed_minutes"] == 5
    assert last_preparation(ctx)["zones"][0]["reached"]


def test_candidate_timing_respects_disabled_learning_and_zero_lead():
    from custom_components.ha_energy_planner.ai_climate import price_window, target_timing

    ctx = _preparation_context("cool")
    ctx.climate_inputs["thermal_model"] = _head_rates("cool", 2, 0)
    assert target_timing(ctx, DEFAULT_OPTIONS, "cool", 20.5, 30)["zones"]["head"]["required_minutes"] == 15
    disabled = {**DEFAULT_OPTIONS, "hvac_thermal_learning_enabled": False}
    assert target_timing(ctx, disabled, "cool", 20.5, 30)["zones"]["head"]["required_minutes"] is None
    assert price_window(ctx, {**DEFAULT_OPTIONS, "hvac_precondition_lead_minutes": 0}) is None


def test_confirmation_after_sampling_preserves_learning_and_tracks_preparation():
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.current_hvac_mode = "off"
    ctx.hvac_control = {
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 23,
        "command_confirmation": True,
    }
    state = _observe_head({}, ctx)
    ctx.created_at += timedelta(minutes=1)
    ctx.current_hvac_mode = "heat"
    ctx.hvac_control.update(
        command_confirmation=False, main_state_committed=True, phase_started_at=ctx.created_at.isoformat()
    )
    state = _observe_head(state, ctx)
    assert state["observations"][0]["mode"] == "off"
    ctx.created_at += timedelta(minutes=4)
    ctx.current_hvac_temperature_c = 23
    ctx.hvac_control = {}
    ctx.climate_engine = _observe_head(state, ctx)
    assert last_preparation(ctx)["observed_minutes"] == 4


@pytest.mark.parametrize("coast", [True, False])
def test_same_bucket_transition_keeps_first_hit_before_drift(coast):
    from custom_components.ha_energy_planner.ai_climate import last_preparation

    ctx = context()
    ctx.hvac_control = {
        "phase": "preconditioning",
        "mode": "heat",
        "precondition_target": 23,
        "main_state_committed": True,
    }
    state = _observe_head({}, ctx)
    ctx.created_at += timedelta(minutes=1)
    if coast:
        ctx.hvac_control.update(phase="pre_peak_coast", phase_started_at=ctx.created_at.isoformat())
    else:
        ctx.hvac_control = {}
    ctx.current_hvac_temperature_c = 23
    ctx.climate_engine = _observe_head(state, ctx)
    result = last_preparation(ctx)
    assert result["observed_minutes"] == 1 and result["zones"][0]["reached"]
    ctx.created_at += timedelta(minutes=4)
    ctx.current_hvac_temperature_c = 22.8
    ctx.climate_engine = _observe_head(ctx.climate_engine, ctx)
    assert last_preparation(ctx) == result


@pytest.mark.parametrize(
    "mode,target,active,drift,deadline,expected",
    [
        ("cool", 22, 2, 1, 120, 20),
        ("heat", 20, 2, -1, 120, 20),
        ("cool", 20, 1, -1, 15, 60),
        ("heat", 22, 1, 1, 15, 60),
        ("cool", 20, 1, -2, 15, 60),
        ("heat", 22, 1, 2, 15, 60),
    ],
)
def test_candidate_passive_drift_reaches_target_without_active_runtime(mode, target, active, drift, deadline, expected):
    from custom_components.ha_energy_planner.ai_climate import target_timing

    ctx = context()
    ctx.climate_inputs["thermal_model"] = _head_rates(mode, active, drift)
    assert target_timing(ctx, DEFAULT_OPTIONS, mode, target, 60)["zones"]["head"]["required_minutes"] == 0
    prediction = target_timing(ctx, DEFAULT_OPTIONS, mode, target, deadline)
    assert prediction["zones"]["head"]["required_minutes"] == expected


@pytest.mark.parametrize("mode,power", [("heat", 0), ("heat", 0.01), ("heat", 0.099), ("off", 0.11), ("cool", 1)])
def test_negative_price_cannot_create_economic_preparation_without_forecast_demand(monkeypatch, mode, power):
    from custom_components.ha_energy_planner import climate_optimizer

    ctx = context(6)
    ctx.slots[0].import_price = 0
    for slot in ctx.slots[1:]:
        slot.import_price = 5
    model = simulation_model()
    candidate, schedule = optimise(ctx, DEFAULT_OPTIONS, model)
    assert candidate is not None
    ctx.slots[0].import_price = -5
    baseline = ClimateTrajectory((21,) * 6, (power,) * 6, active_modes=(mode,) * 6)
    powered = ClimateTrajectory((21,) * 6, (1, 0, 0, 0, 0, 0))
    monkeypatch.setattr(climate_optimizer, "simulate", lambda *a, **kw: powered if "start" in kw else baseline)
    candidate, decision = optimise(ctx, DEFAULT_OPTIONS, model)
    assert candidate is None
    assert decision["rejected"]["no_forecast_hvac_demand"]
    assert revalidate_schedule(ctx, DEFAULT_OPTIONS, model, schedule) is None


def test_economic_simulation_needs_forecast_not_repeated_observation():
    ctx = context()
    ctx.weather_evidence = {"source_type": "point_value_repeated"}
    assert simulate(ctx, simulation_model(), DEFAULT_OPTIONS, mode="heat") is None


def test_off_mode_above_standby_threshold_cannot_justify_economic_cooling():
    ctx = context()
    ctx.current_hvac_mode = "off"
    ctx.current_outdoor_temperature_c = 17.9
    for index, slot in enumerate(ctx.slots):
        slot.outdoor_temperature_forecast_c = 17.9
        slot.import_price = 5 if index else -5
    model = simulation_model()
    model["physical"]["cool"] = model["physical"].pop("heat")
    model["physical"]["cool"]["coefficients"] = [0.05, -1.5]
    model["validation"]["cool"] = model["validation"].pop("heat")
    for sample in model["normal"]:
        # Warmer historical rooms provide cooling power evidence, but the
        # matched observations for today's comfortable room were all off.
        active = sample["temperature"] == 24
        sample.update(outdoor=17.9, mode="cool" if active else "off", power_kw=1 if active else 0.11)
    opts = {**DEFAULT_OPTIONS, "hvac_preconditioning_mode": "cooling_only"}
    baseline = simulate(ctx, model, opts, mode="cool")
    assert baseline.active_modes == ("off",) * 6
    assert baseline.powers_kw == pytest.approx((0.11,) * 6)
    assert baseline.temperatures[-1] < ctx.current_hvac_temperature_c
    candidate, decision = optimise(ctx, opts, model)
    assert candidate is None
    assert decision["rejected"]["no_forecast_hvac_demand"]


def test_idle_cooling_and_off_draw_cannot_combine_into_active_demand():
    earlier = NOW - timedelta(days=7)
    history = [row(earlier, mode="cool", power_kw=0.08) for _ in range(3)]
    history.extend(row(earlier, mode="off", power_kw=0.15) for _ in range(2))
    prediction = neighbours(history, row(mode="cool"), "UTC")
    assert prediction.power_kw == pytest.approx(0.108)
    assert prediction.mode == "cool"
    assert prediction.active_mode == "off"


@pytest.mark.parametrize("modes", [(), ("cool",), ("cool",) * 3])
def test_incomplete_mode_alignment_cannot_establish_coast_demand(modes):
    baseline = ClimateTrajectory((22, 22), (1, 1), active_modes=modes)
    assert not baseline.has_coast_demand("cool", 0, 2)


@pytest.mark.parametrize("active_count,expected", [(6, "off"), (7, "cool")])
def test_equally_weighted_cooling_history_requires_strict_majority(active_count, expected):
    times = [NOW - timedelta(weeks=week, minutes=offset) for week in range(1, 7) for offset in (-5, 5)]
    history = [row(at, mode="cool", power_kw=1 if i < active_count else 0.08) for i, at in enumerate(times)]
    prediction = neighbours(history, row(mode="cool"), "UTC")
    assert prediction.neighbours == 12
    assert prediction.active_mode == expected
