"""Physical, economic and failure invariants for bounded EV planning."""

from datetime import UTC, datetime, timedelta
from itertools import product
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
from custom_components.ha_energy_planner.ev import ChargeEconomics, EVChargeSchedule, EVStartAuthorization
from custom_components.ha_energy_planner.ev_optimization import (
    _battery_simulator,
    _charge_curve,
    _charge_interval,
    _EVDraw,
    optimise_ev,
)
from custom_components.ha_energy_planner.ev_policy import finite, power_capability, strategy
from custom_components.ha_energy_planner.ev_telemetry import measured, update_ev_telemetry
from custom_components.ha_energy_planner.models import DecisionContext, DecisionSlot, InputHealth, OccupancyState

NOW = datetime(2026, 9, 13, tzinfo=UTC)


def context(prices=(0.2, 0.1, 0.3, 0.4), *, load=1, pv=0):
    return DecisionContext(
        NOW,
        "test",
        [DecisionSlot(NOW + timedelta(minutes=5 * i), p, 0.05, pv, load) for i, p in enumerate(prices)],
        None,
        40,
        OccupancyState.UNKNOWN,
        InputHealth.HEALTHY,
        ev_connected=True,
        ev_charging=False,
        ev_target_soc_percent=45,
    )


def solve(ctx, *, carbon_weight=0, ready_by=None, **options):
    settings = {
        **DEFAULT_OPTIONS,
        "ev_charge_rate_kw": 6,
        "ev_soc_per_kwh": 10,
        "ev_readiness_buffer_minutes": 0,
        **options,
    }
    target = ctx.ev_target_soc_percent
    return optimise_ev(
        ctx,
        settings,
        target=target,
        ready_by=ready_by or NOW + timedelta(minutes=5 * len(ctx.slots)),
        earliest_start=NOW,
        charge_rate_kw=6,
        soc_per_kwh=10,
        standard=EVChargeSchedule([], target, 40, target - 40, True, "test"),
        carbon_weight=carbon_weight,
    )


def number(unit="kW", current=6, low=1, high=6, step=1):
    return SimpleNamespace(
        entity_id="number.charger",
        state=str(current),
        attributes={"unit_of_measurement": unit, "min": low, "max": high, "step": step},
    )


def test_capacity_is_part_of_allocation():
    ctx = context((0.01, 0.2, 0.3))
    ctx.slots[0].baseline_load_forecast_upper_kw = 9
    schedule, evidence = solve(ctx)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["capacity_excluded_slots"] == 1
    assert evidence["search_status"] == "valid_schedule"


def test_partial_current_and_deadline_do_not_create_energy():
    ctx = context((0.01, 0.2))
    ctx.created_at = NOW + timedelta(minutes=3)
    schedule, _ = solve(ctx)
    assert len(schedule.allocations) == 2
    assert schedule.allocations[0].added_soc_percent == pytest.approx(2)
    assert sum(a.added_soc_percent for a in schedule.allocations) == pytest.approx(5)


def test_only_winning_candidate_materializes_partial_allocations(monkeypatch):
    from custom_components.ha_energy_planner import ev_optimization

    construct = Mock(wraps=ev_optimization.EVChargeAllocation)
    monkeypatch.setattr(ev_optimization, "EVChargeAllocation", construct)
    ctx = context((0.01, 0.2, 0.3, 0.4))
    ctx.created_at = NOW + timedelta(minutes=3)
    schedule, evidence = solve(ctx)

    assert evidence["candidate_evaluations"] > len(schedule.allocations)
    assert construct.call_count == len(schedule.allocations) == 2
    assert schedule.allocations[0].valid_at == NOW
    assert schedule.allocations[0].added_soc_percent == pytest.approx(2)
    assert sum(item.added_soc_percent for item in schedule.allocations) == pytest.approx(5)
    assert evidence["latest_validated_start"] == (NOW + timedelta(minutes=15)).isoformat()


@pytest.mark.parametrize(("performance", "learned"), [
    ({}, False),
    ({"bands": {}, "aggregate": {}}, False),
    ({"bands": {"0": {"minutes": 60, "sessions": 2, "soc_per_kwh": 10}},
      "aggregate": {"minutes": 59, "soc_per_kwh": 10}}, False),
    ({"bands": {"0": {"minutes": 60, "sessions": 3, "soc_per_kwh": 10}}}, True),
    ({"aggregate": {"minutes": 60, "soc_per_kwh": 10}}, True),
])
def test_ev_search_reuses_delivery_projection_when_rates_match(monkeypatch, performance, learned):
    from custom_components.ha_energy_planner import ev_optimization

    integrate = Mock(wraps=ev_optimization._charge_interval)
    monkeypatch.setattr(ev_optimization, "_charge_interval", integrate)
    ctx = context((0.1, 0.2))
    ctx.ev_evidence["performance"] = performance
    schedule, evidence = solve(ctx, ev_charging_strategy="split")

    assert not schedule.infeasible
    assert evidence["expected_completion"] == (NOW + timedelta(minutes=5)).isoformat()
    expected_calls = [call for call in integrate.call_args_list if call.kwargs.get("expected")]
    assert bool(expected_calls) is learned
    if learned:
        assert evidence["conservative_completion"] == (NOW + timedelta(minutes=5, seconds=33.333333)).isoformat()
    else:
        assert evidence["conservative_completion"] == evidence["expected_completion"]


def test_buffer_is_soft_but_earlier_completion_wins():
    ctx = context((0.4, 0.3, 0.2, 0.01))
    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=15)
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["readiness_margin_minutes"] == pytest.approx(15)
    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=60)
    assert not schedule.infeasible
    assert evidence["search_status"] == "valid_schedule"


def test_continuous_matches_exhaustive_single_slot_oracle():
    for prices in product((-0.1, 0.1, 1), repeat=4):
        schedule, evidence = solve(context(prices))
        best = min(range(len(prices)), key=lambda index: (prices[index], index == 0, index))
        assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5 * best)
        assert evidence["modelled_incremental_cost"] == pytest.approx(min(prices) * 0.5)


def test_variable_power_uses_supported_steps_and_capacity():
    ctx = context((0.1, 0.2, 0.3), load=7)
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    ctx.ev_evidence["power_limit_mapped"] = True
    schedule, evidence = solve(ctx)
    assert not schedule.infeasible
    assert max(evidence["physical_power_by_time"].values()) <= 3
    ctx.ev_evidence["power_capability"] = None
    schedule, evidence = solve(ctx)
    assert schedule.infeasible
    assert not schedule.allocations


def test_continuous_idle_comparison_can_wait_for_a_variable_power_solar_run() -> None:
    ctx = context((0.05, 0.30, 0.30, 0.30), load=0)
    for slot, pv in zip(ctx.slots, (1, 3, 3, 0), strict=True):
        slot.pv_forecast_kw = pv
        slot.export_price = 0
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})

    schedule, evidence = solve(ctx, ev_charging_strategy="continuous", ev_readiness_buffer_minutes=5)

    later_slots = [NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)]
    assert [allocation.valid_at for allocation in schedule.allocations] == later_slots
    assert evidence["physical_power_by_time"] == {at.isoformat(): 3 for at in later_slots}
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_no_clear_start_saving"
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(minutes=15)).isoformat()
    assert comparison["start_now"]["estimated_cost"] == comparison["wait"]["estimated_cost"] == 0


@pytest.mark.parametrize(("target", "selected_strategy"), [
    (45.0, "continuous"), (45.0, "split"), (45.0, "adaptive"), (45.5, "continuous"),
])
def test_wait_can_hold_a_solar_setpoint_to_preserve_action_allowance(target: float, selected_strategy: str) -> None:
    ctx = context((0.05, 0.30, 0.30, 0.30), load=0)
    for slot, pv in zip(ctx.slots, (0, 3, 4, 0), strict=True):
        slot.pv_forecast_kw = pv
        slot.export_price = 0
    ctx.ev_target_soc_percent = target
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})

    schedule, evidence = solve(
        ctx, ev_charging_strategy=selected_strategy, ev_readiness_buffer_minutes=5, max_daily_ev_actions=2,
    )

    comparison = evidence["start_comparison"]
    if target == 45:
        later_slots = [NOW + timedelta(minutes=5), NOW + timedelta(minutes=10)]
        assert [allocation.valid_at for allocation in schedule.allocations] == later_slots
        assert evidence["physical_power_by_time"] == {at.isoformat(): 3 for at in later_slots}
        assert comparison["reason"] == "ev_wait_lower_cost"
        assert comparison["wait"]["estimated_cost"] == 0
    else:
        assert schedule.allocations[0].valid_at == NOW
        assert comparison["reason"] == "ev_start_clear_saving"


@pytest.mark.parametrize("selected_strategy", ["continuous", "split", "adaptive"])
def test_wait_can_hold_one_setpoint_when_grid_headroom_varies(selected_strategy: str) -> None:
    ctx = context((0.30,) * 3 + (0.60,) * 6 + (0.05,) * 12, load=0)
    ctx.created_at = NOW + timedelta(minutes=15)
    for index, slot in enumerate(ctx.slots):
        slot.valid_at = ctx.created_at + timedelta(minutes=5 * index)
        if index >= 3:
            slot.baseline_load_forecast_kw = 1 + index % 2
    ctx.ev_target_soc_percent = 54
    ctx.ev_evidence["remaining_actions"] = 2
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})

    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(hours=2), ev_charging_strategy=selected_strategy,
        ev_readiness_buffer_minutes=30, grid_import_limit_kw=6,
    )

    assert schedule.allocations[0].valid_at == NOW + timedelta(hours=1)
    assert set(evidence["physical_power_by_time"].values()) == {4}
    assert evidence["planned_transitions"] == 2
    comparison = evidence["start_comparison"]
    assert comparison["decision"] == "wait"
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(hours=1, minutes=21)).isoformat()
    assert comparison["wait"]["estimated_cost"] == pytest.approx(0.07)


@pytest.mark.parametrize("budget", [0.01, 1])
def test_continuous_session_pauses_at_premium_price_when_normal_window_suffices(budget):
    ctx = context((0.5, 0.1, 0.1, 0.1))
    ctx.ev_charging = True
    ctx.ev_target_soc_percent = 50
    schedule, evidence = solve(
        ctx, ev_charging_strategy="continuous", ev_price_limit_enabled=True, ev_max_import_price=0.2,
        ev_price_policy="departure_priority", ev_emergency_price=0.6, ev_emergency_budget=budget,
    )

    assert evidence["search_status"] == "valid_schedule"
    assert evidence["planned_emergency_extra"] == 0
    assert [a.valid_at for a in schedule.allocations] == [ctx.slots[1].valid_at, ctx.slots[2].valid_at]


def test_emergency_only_when_normal_prices_cannot_meet_target():
    ctx = context((0.5, 0.1))
    schedule, evidence = solve(
        ctx,
        ev_price_limit_enabled=True,
        ev_max_import_price=0.2,
        ev_price_policy="departure_priority",
        ev_emergency_price=0.6,
        ev_emergency_budget=0.5,
    )
    assert schedule.allocations[0].import_price == 0.1
    assert evidence["planned_emergency_extra"] == 0
    ctx.ev_target_soc_percent = 50
    schedule, evidence = solve(
        ctx,
        ev_price_limit_enabled=True,
        ev_max_import_price=0.2,
        ev_price_policy="departure_priority",
        ev_emergency_price=0.6,
        ev_emergency_budget=0.15,
    )
    assert not schedule.infeasible
    assert evidence["planned_emergency_extra"] == pytest.approx(0.15)
    ctx.ev_evidence["emergency_spend"] = 0.15
    schedule, evidence = solve(
        ctx,
        ev_price_limit_enabled=True,
        ev_max_import_price=0.2,
        ev_price_policy="departure_priority",
        ev_emergency_price=0.6,
        ev_emergency_budget=0.15,
    )
    assert schedule.infeasible
    assert evidence["emergency_budget_remaining"] == 0


@pytest.mark.parametrize("selected_strategy", ["split", "adaptive"])
def test_premium_search_compares_a_later_contiguous_window(selected_strategy: str) -> None:
    tariffs = (
        (0, 2.5, 0.20), (2.5, 5, 0.20), (5, 15, 0.80), (15, 20, 0.20),
        (20, 25, 0.80), (25, 27.5, 0.19), (35, 37.5, 0.19),
    )
    ctx = context(tuple(price for _, _, price in tariffs), load=0)
    for slot, (start, end, _) in zip(ctx.slots, tariffs, strict=True):
        slot.valid_at = NOW + timedelta(minutes=start)
        slot.end_at = NOW + timedelta(minutes=end)

    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(minutes=40), ev_charging_strategy=selected_strategy,
        ev_readiness_buffer_minutes=5, max_daily_ev_actions=2, ev_price_limit_enabled=True,
        ev_max_import_price=0.10, ev_price_policy="departure_priority",
        ev_emergency_price=0.50, ev_emergency_budget=0.20,
    )

    assert [allocation.valid_at for allocation in schedule.allocations] == [NOW + timedelta(minutes=15)]
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_no_clear_start_saving"
    assert comparison["start_now_saving_min"] == comparison["start_now_saving_max"] == 0
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(minutes=20)).isoformat()


def test_retained_plan_requires_meaningful_savings():
    ctx = context((0.3, 0.2, 0.1))
    retained = NOW + timedelta(minutes=5)
    ctx.ev_evidence["retained_schedule"] = [{"valid_at": retained.isoformat(), "physical_power_kw": 6}]
    schedule, evidence = solve(ctx)
    assert schedule.allocations[0].valid_at == retained
    assert evidence["schedule_change_reason"] == "saving_below_schedule_change_threshold"
    ctx.slots[1].baseline_load_forecast_upper_kw = 9
    schedule, _ = solve(ctx)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=10)


def test_battery_reserve_and_opportunity_cost():
    ctx = context((0.1, 1, 1, 1), pv=0)
    ctx.slots[0].pv_forecast_kw = 7
    ctx.current_battery_soc_percent = 10
    ctx.current_enphase_profile = ctx.enphase_self_consumption_profile = "self"
    model = _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5))
    assert model.cost is not None
    baseline = model.cost({})
    candidate = model.cost({0: _EVDraw(0.5, 5 / 60)})
    assert model.unavailable_reason is None
    assert model.terminal_value > 0
    assert candidate > baseline
    ctx.current_enphase_profile = "opaque ai"
    unavailable = _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5))
    assert unavailable.unavailable_reason == "battery_profile_or_model_unavailable"
    ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "backup"
    assert _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5)).cost is not None
    ctx.slots[-1].import_price = None
    incomplete = _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5))
    assert incomplete.unavailable_reason == "battery_forecast_incomplete"


@pytest.mark.parametrize(("cap", "effective_price", "battery_cost"), [
    (None, -0.08, -0.08 / 3), (0, 0, 0), (2, -0.02, -0.08 / 12),
])
@pytest.mark.parametrize("charge_index", [0, 2])
def test_ev_displaces_only_export_that_could_reach_the_grid(
    cap: float | None, effective_price: float, battery_cost: float, charge_index: int,
) -> None:
    ctx = context((0.2,) * (charge_index + 1), pv=6)
    slot = ctx.slots[charge_index]
    slot.export_price = -0.08
    economics = ChargeEconomics.from_slot(slot, cap)
    assert economics.components(4) == pytest.approx((effective_price, 4, 0))
    ctx.current_battery_soc_percent = 100
    ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "backup"
    simulate = _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5), export_limits={slot.valid_at: cap}).cost
    assert simulate is not None
    before = simulate({})
    after = simulate({charge_index: _EVDraw(4 / 12, 5 / 60)})
    assert after - before == pytest.approx(battery_cost)


@pytest.mark.parametrize("battery", [False, True])
@pytest.mark.parametrize(("minutes", "expected"), [(1, 0.0067), (3, 0.04), (5, 0.0933)])
def test_export_hold_ends_during_ev_comparison(battery, minutes, expected):
    ctx = context((0.2, 0.1), load=0, pv=0)
    ctx.slots[0].pv_forecast_kw, ctx.slots[0].export_price = 4, 0.30
    ctx.ev_target_soc_percent = 40 + minutes
    if battery:
        ctx.current_battery_soc_percent = 100
        ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "backup"
    ctx.export_limit = {
        "feedback_ready": True, "feedback": {"watts": 0}, "deferred": True,
        "reason": "export_limit_change_rate_limited",
        "next_eligible_change_at": (NOW + timedelta(minutes=2)).isoformat(),
        "blocks": [{"start": NOW.isoformat(), "end": (NOW + timedelta(minutes=10)).isoformat(), "watts": None}],
    }
    schedule, evidence = solve(ctx)
    comparison = evidence["start_comparison"]
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(expected)
    assert comparison["wait"]["estimated_cost"] == pytest.approx(0.01 * minutes)
    assert schedule.allocations[0].valid_at == (NOW if minutes == 1 else NOW + timedelta(minutes=5))


def test_partial_ev_charge_can_import_while_the_rest_of_the_slot_exports() -> None:
    ctx = context((0.50, 0), pv=5)
    ctx.slots[0].export_price = -0.20
    ctx.slots[1].pv_forecast_kw = 0
    ctx.current_battery_soc_percent = 100
    ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "backup"
    ctx.ev_target_soc_percent = 42.5
    ctx.export_limit = {"ready": True, "blocks": [{
        "start": NOW.isoformat(), "end": (NOW + timedelta(minutes=5)).isoformat(), "watts": 3000,
    }]}

    schedule, evidence = solve(ctx)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_lower_cost"
    # During the 2.5-minute charge, grid imports rise by 2 kW and exports fall by 3 kW.
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(0.0167)
    assert comparison["wait"]["estimated_cost"] == 0


def test_capped_export_credits_use_the_same_point_forecast_as_home_exports() -> None:
    ctx = context((0.1, 0.1), load=0, pv=12)
    ctx.slots[0].pv_forecast_lower_kw = 7
    ctx.slots[1].pv_forecast_lower_kw = 12
    for slot in ctx.slots:
        slot.export_price = -0.20
    ctx.export_limit = {"ready": True, "blocks": [{
        "start": NOW.isoformat(), "end": (NOW + timedelta(minutes=10)).isoformat(), "watts": 5000,
    }]}

    schedule, evidence = solve(ctx)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now"]["estimated_cost"] == comparison["wait"]["estimated_cost"] == 0


@pytest.mark.parametrize("confirmed_watts", [0, 2000, None])
def test_unready_export_control_uses_the_verified_current_limit(confirmed_watts: int | None) -> None:
    ctx = context((0.20, 0), load=0)
    ctx.slots[0].pv_forecast_kw = 6
    ctx.slots[0].export_price = -0.20
    ctx.export_limit = {
        "ready": False, "feedback_ready": True, "feedback": {"watts": confirmed_watts},
        "reason": "export_limit_services_unavailable",
    }

    schedule, evidence = solve(ctx)

    comparison = evidence["start_comparison"]
    if confirmed_watts == 0:
        assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
        assert comparison["reason"] == "ev_wait_no_clear_start_saving"
    else:
        assert schedule.allocations[0].valid_at == NOW
        assert comparison["reason"] == "ev_start_clear_saving"


@pytest.mark.parametrize("unsettled_by", ["feedback", "pending", "restoring"])
def test_unverified_export_feedback_cannot_authorize_a_start_from_avoided_export_cost(unsettled_by: str) -> None:
    ctx = context((0.20, 0.20, 0.20), load=0, pv=6)
    for slot, export_price in zip(ctx.slots, (-0.30, 0, 0), strict=True):
        slot.export_price = export_price
    ctx.export_limit = {
        "ready": False,
        "feedback_ready": unsettled_by != "feedback",
        "feedback": {"watts": 0},
        "ownership": {unsettled_by: True},
    }

    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=5)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["start_comparison"]["reason"] == "ev_wait_no_clear_start_saving"


@pytest.mark.parametrize("later_export_allowed", [False, True])
def test_wait_credits_negative_export_only_after_a_projected_cap_release(later_export_allowed: bool) -> None:
    ctx = context((0.20, 0.20), load=0, pv=6)
    ctx.slots[0].export_price = 0
    ctx.slots[1].pv_forecast_kw = 4
    ctx.slots[1].export_price = -0.30
    later = NOW + timedelta(minutes=5)
    ctx.export_limit = {
        "ready": later_export_allowed, "feedback_ready": True, "feedback": {"watts": 0},
        "blocks": [
            {"start": NOW.isoformat(), "end": later.isoformat(), "watts": 0},
            {"start": later.isoformat(), "end": (NOW + timedelta(minutes=10)).isoformat(), "watts": None},
        ],
    }

    schedule, evidence = solve(ctx)

    assert schedule.allocations[0].valid_at == (later if later_export_allowed else NOW)
    comparison = evidence["start_comparison"]
    assert comparison["wait"]["estimated_cost"] == pytest.approx(-0.0667 if later_export_allowed else 0.0333)


@pytest.mark.parametrize("export_limit_kw", [0.0, 1.0])
@pytest.mark.parametrize("export_price", [-0.2, 0.2])
def test_capped_exports_cannot_go_negative_when_charging_imports_grid_power(
    export_limit_kw: float, export_price: float,
) -> None:
    slot = DecisionSlot(NOW, 0.3, export_price, 2, 0)

    effective_price, solar_kw, grid_kw = ChargeEconomics.from_slot(slot, export_limit_kw).components(6)

    assert (solar_kw, grid_kw) == (2, 4)
    assert effective_price == pytest.approx((4 * 0.3 + export_limit_kw * export_price) / 6, abs=1e-6)


@pytest.mark.parametrize("profile", ["Backup", "AI Optimisation"])
def test_capped_battery_simulation_checks_the_conservative_forecast(profile: str) -> None:
    ctx = context((0.30, 0.10), load=0)
    ctx.slots[0].pv_forecast_kw = 6
    ctx.slots[0].pv_forecast_lower_kw = 0
    ctx.slots[0].baseline_load_forecast_upper_kw = 1
    ctx.slots[0].export_price = -0.20
    ctx.current_battery_soc_percent = 100
    ctx.current_enphase_profile = profile
    ctx.enphase_full_backup_profile = "Backup"
    ctx.export_limit = {"ready": True, "blocks": [{
        "start": NOW.isoformat(), "end": (NOW + timedelta(minutes=10)).isoformat(), "watts": 6000,
    }]}

    schedule, evidence = solve(ctx)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(0.15)
    assert comparison["start_now_saving_min"] == pytest.approx(-0.10)
    assert comparison["start_now_saving_max"] >= 0.15


@pytest.mark.parametrize("export_setting", [6000, None, "unmapped"])
def test_idle_comparison_pairs_each_forecast_before_claiming_savings(export_setting: int | str | None) -> None:
    ctx = context((0.10, 0.20, 0.30), load=0, pv=6)
    for slot, export_price in zip(ctx.slots, (0.09, 0.0, 0.0), strict=True):
        slot.pv_forecast_lower_kw = 0
        slot.export_price = export_price
    if export_setting != "unmapped":
        ctx.export_limit = {"ready": True, "blocks": [{
            "start": NOW.isoformat(), "end": (NOW + timedelta(minutes=15)).isoformat(), "watts": export_setting,
        }]}

    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=5)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(0.05)
    assert comparison["wait"]["estimated_cost"] == pytest.approx(0.10)
    assert comparison["start_now_saving_min"] == pytest.approx(-0.045)
    assert comparison["start_now_saving_max"] == pytest.approx(0.05)


def test_capped_forecast_can_use_conservative_capacity_when_point_solar_is_missing() -> None:
    ctx = context((0.2, 0.1), load=0)
    ctx.slots[0].pv_forecast_kw = None
    ctx.slots[0].pv_forecast_lower_kw = 0
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    ctx.export_limit = {"ready": True, "blocks": [{
        "start": NOW.isoformat(), "end": (NOW + timedelta(minutes=5)).isoformat(), "watts": 0,
    }]}

    schedule, evidence = solve(ctx)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["start_comparison"]["reason"] == "ev_wait_lower_cost"


def test_unknown_battery_cost_can_make_a_solar_saving_inconclusive() -> None:
    ctx = context((0.2, 0.1), pv=7)
    ctx.slots[1].pv_forecast_kw = 0
    ctx.current_enphase_profile = "AI Optimisation"
    schedule, evidence = solve(ctx)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now_saving_min"] == pytest.approx(-0.05)
    assert comparison["start_now_saving_max"] == pytest.approx(0.025)


@pytest.mark.parametrize("profile", [None, "AI Optimisation"])
def test_unobserved_battery_profile_uses_supported_scenarios(profile: str | None) -> None:
    ctx = context((0.10, 0.20, 0, 0, 0), load=0)
    ctx.slots[0].baseline_load_forecast_kw = 6
    ctx.current_battery_soc_percent = 95
    ctx.current_enphase_profile = profile
    ctx.enphase_self_consumption_profile = "Self Consumption"

    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(minutes=10), battery_max_discharge_kw=6, grid_import_limit_kw=15,
    )

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now_saving_min"] == pytest.approx(-0.05)
    assert comparison["start_now_saving_max"] == pytest.approx(0.05)


def test_uncapped_battery_comparison_uses_conservative_and_point_forecasts() -> None:
    ctx = context((0.20, 0.40, 1.00), load=3)
    ctx.current_battery_soc_percent = 22
    ctx.current_enphase_profile = "AI Optimisation"
    for slot, upper_load, pv in zip(ctx.slots, (3, 7, 4), (0, 6, 5), strict=True):
        slot.baseline_load_forecast_upper_kw = upper_load
        slot.pv_forecast_kw = pv
        slot.pv_forecast_lower_kw = 0

    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(minutes=10), battery_max_discharge_kw=6, grid_import_limit_kw=30,
    )

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now_saving_min"] == pytest.approx(-0.0669)
    assert comparison["start_now_saving_max"] == pytest.approx(0.10)


def test_a_cheaper_wait_does_not_reduce_the_readiness_buffer() -> None:
    ctx = context((0.4, 0.1, 0.1))
    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=10)
    assert schedule.allocations[0].valid_at == NOW
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_misses_readiness_buffer"
    assert schedule.start_authorization is EVStartAuthorization.START_ALLOWED
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(minutes=10)).isoformat()
    assert comparison["start_now_saving_min"] == pytest.approx(-0.15)


def test_idle_start_preserves_remaining_margin_when_both_schedules_miss_the_buffer() -> None:
    ctx = context((0.30, 0.10, 0.10))
    ctx.ev_target_soc_percent = 50
    schedule, evidence = solve(ctx, ev_readiness_buffer_minutes=10)

    assert schedule.allocations[0].valid_at == NOW
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_start_preserves_readiness_margin"
    assert comparison["start_now"]["conservative_completion"] == (NOW + timedelta(minutes=10)).isoformat()
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(minutes=15)).isoformat()


def test_idle_start_comparison_explains_the_carbon_preference() -> None:
    ctx = context((0.1, 0.2))
    ctx.slots[0].carbon_intensity_g_per_kwh = 900
    ctx.slots[1].carbon_intensity_g_per_kwh = 10
    schedule, evidence = solve(ctx, carbon_weight=1)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_preferred_by_policy"
    assert comparison["start_now_saving_min"] == pytest.approx(0.05)
    ctx.slots[1].import_price = 0.1
    ctx.slots[0].carbon_intensity_g_per_kwh = 10
    ctx.slots[1].carbon_intensity_g_per_kwh = 900
    schedule, evidence = solve(ctx, carbon_weight=1)
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["start_comparison"]["reason"] == "ev_start_preferred_by_policy"
    assert schedule.start_authorization is EVStartAuthorization.CURRENT_EXPORT_REQUIRED
    ctx.slots[0].import_price = 0.2
    schedule, evidence = solve(ctx, carbon_weight=1)
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["start_comparison"]["reason"] == "ev_start_preferred_by_policy"
    assert evidence["start_comparison"]["start_now_saving_min"] == pytest.approx(-0.05)


def test_idle_start_comparison_respects_the_active_minimum_pause() -> None:
    ctx = context((0.1, 0.2))
    ctx.ev_evidence["last_transition_at"] = (NOW - timedelta(minutes=10)).isoformat()
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive")
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["start_comparison"]["reason"] == "minimum_dwell_active"


@pytest.mark.parametrize("observed_charging", [True, None])
def test_off_charger_must_compare_before_starting_with_ambiguous_feedback(observed_charging: bool | None) -> None:
    ctx = context((0.4, 0.1))
    ctx.ev_charging = observed_charging
    ctx.ev_evidence["start_control_off"] = True

    schedule, evidence = solve(ctx, ev_charging_strategy="continuous")

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["start_comparison"]["reason"] == "ev_wait_lower_cost"
    assert schedule.start_authorization is EVStartAuthorization.CONTINUATION_ONLY


def test_measured_draw_preserves_continuous_charging_when_the_connector_reports_off() -> None:
    ctx = context((0.4, 0.1))
    ctx.ev_evidence.update(start_control_off=True, measured_charging=True)

    schedule, evidence = solve(ctx, ev_charging_strategy="continuous")

    assert schedule.allocations[0].valid_at == NOW
    assert "start_comparison" not in evidence


def test_idle_wait_cannot_claim_readiness_inside_an_active_pause() -> None:
    ctx = context((0.1, 0.2, 0.25, 0.3))
    ctx.ev_evidence["last_transition_at"] = (NOW - timedelta(minutes=1)).isoformat()

    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive", ev_readiness_buffer_minutes=10)

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=15)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "minimum_dwell_active"
    assert comparison["wait"]["conservative_completion"] == (NOW + timedelta(minutes=20)).isoformat()


def test_equal_cost_carbon_comparison_preserves_the_cleanest_start() -> None:
    ctx = context((0.1, 0.1, 0.1, 0.1))
    ctx.ev_target_soc_percent = 50
    for slot, intensity in zip(ctx.slots, (2, 1000, 1, 100), strict=True):
        slot.carbon_intensity_g_per_kwh = intensity

    schedule, evidence = solve(ctx, ev_charging_strategy="split", carbon_weight=1)

    assert [item.valid_at for item in schedule.allocations] == [NOW, NOW + timedelta(minutes=10)]
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_start_preferred_by_policy"
    assert comparison["wait"]["start"] == (NOW + timedelta(minutes=10)).isoformat()
    assert comparison["start_now_saving_min"] == comparison["start_now_saving_max"] == 0


@pytest.mark.parametrize("retained_start", [False, True])
def test_equal_readiness_with_no_clear_saving_waits_even_if_buffer_is_impossible(retained_start: bool) -> None:
    ctx = context((0.20, 0.10, 0.30), load=0)
    ctx.created_at += timedelta(minutes=2, seconds=30)
    ctx.slots[0].pv_forecast_kw = 6
    ctx.slots[1].valid_at += timedelta(minutes=5)
    ctx.slots[1].baseline_load_forecast_upper_kw = 3
    ctx.slots[2].valid_at += timedelta(minutes=10)
    ctx.ev_target_soc_percent = 47.5
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    ctx.current_enphase_profile = "AI Optimisation"
    if retained_start:
        ctx.ev_evidence["retained_schedule"] = [
            {"valid_at": ctx.slots[index].valid_at.isoformat(), "physical_power_kw": 6} for index in (0, 2)
        ]

    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(minutes=25), ev_charging_strategy="split",
        ev_readiness_buffer_minutes=20, grid_import_limit_kw=6, max_daily_ev_actions=4,
    )

    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=10)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_saving_uncertain"
    assert comparison["start_now"]["conservative_completion"] == comparison["wait"]["conservative_completion"]
    assert comparison["start_now_saving_min"] <= 0 < comparison["start_now_saving_max"]


def test_idle_start_can_avoid_a_short_future_charge_and_pause() -> None:
    ctx = context((0.2, 0.1, 0.1))
    ctx.ev_target_soc_percent = 50
    ctx.slots[2].valid_at = NOW + timedelta(minutes=20)
    schedule, evidence = solve(ctx, ready_by=NOW + timedelta(minutes=25), ev_charging_strategy="adaptive")
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["start_comparison"]["reason"] == "ev_start_respects_dwell"


def test_fragmented_seeds_still_allow_a_later_contiguous_window() -> None:
    ctx = context((0.10, 0.50, 0.10, 0.30, 0.30, 0.20))
    ctx.ev_target_soc_percent = 50
    for slot, offset in zip(ctx.slots, (0, 15, 25, 45, 50, 70), strict=True):
        slot.valid_at = NOW + timedelta(minutes=offset)
    schedule, evidence = solve(ctx, ready_by=NOW + timedelta(minutes=80), ev_charging_strategy="adaptive")
    assert [item.valid_at for item in schedule.allocations] == [
        NOW + timedelta(minutes=45), NOW + timedelta(minutes=50),
    ]
    assert evidence["readiness_dwell_exceptions"] == 0
    assert evidence["start_comparison"]["decision"] == "wait"


@pytest.mark.parametrize("selected_strategy", ["split", "adaptive"])
def test_idle_comparison_checks_cheaper_whole_windows_before_fragmented_refinement(selected_strategy: str) -> None:
    prices = [0.50] * 144
    prices[:12] = [0.20] * 12
    prices[24:30] = [0.05] * 6
    prices[48:66] = [0.10] * 18
    prices[84:90] = [0.05] * 6
    ctx = context(prices, load=0)
    ctx.ev_target_soc_percent = 49.2
    ctx.ev_evidence["remaining_actions"] = 2

    schedule, evidence = optimise_ev(
        ctx, {**DEFAULT_OPTIONS, "ev_charging_strategy": selected_strategy, "ev_readiness_buffer_minutes": 30},
        target=49.2, ready_by=NOW + timedelta(hours=12), earliest_start=NOW, charge_rate_kw=6, soc_per_kwh=1.6,
        standard=EVChargeSchedule([], 49.2, 40, 9.2, True, "test"),
    )

    assert not schedule.infeasible
    assert schedule.allocations[0].valid_at == NOW + timedelta(hours=4)
    comparison = evidence["start_comparison"]
    assert comparison["reason"] == "ev_wait_lower_cost"
    finish = NOW + timedelta(hours=4, minutes=57, seconds=30)
    assert comparison["wait"]["conservative_completion"] == finish.isoformat()
    assert comparison["wait"]["estimated_cost"] == pytest.approx(0.575)
    assert evidence["planned_transitions"] == 2
    assert evidence["candidate_evaluations"] <= evidence["search_limit"]


def test_idle_search_respects_a_budget_exhausted_during_seed_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.ha_energy_planner import ev_optimization

    monkeypatch.setattr(ev_optimization, "MAX_EVALUATIONS", 1)
    schedule, evidence = solve(context(), ev_charging_strategy="adaptive")
    assert schedule.infeasible
    assert evidence["candidate_evaluations"] == 1
    assert evidence["start_comparison"]["start_now"] is None
    assert evidence["start_comparison"]["wait"] is None


def test_idle_search_can_keep_a_valid_wait_when_refinement_runs_out_of_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.ha_energy_planner import ev_optimization

    ctx = context((0.1, 0.1, 0.05, 0.1))
    ctx.ev_target_soc_percent = 50
    for slot, offset in zip(ctx.slots, (0, 10, 15, 25), strict=True):
        slot.valid_at = NOW + timedelta(minutes=offset)
    monkeypatch.setattr(ev_optimization, "MAX_EVALUATIONS", 8)
    schedule, evidence = solve(
        ctx, ready_by=NOW + timedelta(minutes=30), ev_charging_strategy="adaptive", max_daily_ev_actions=4,
    )
    assert [item.valid_at for item in schedule.allocations] == [
        NOW + timedelta(minutes=10), NOW + timedelta(minutes=15),
    ]
    assert evidence["candidate_evaluations"] == evidence["search_limit"] == 8
    assert evidence["start_comparison"]["decision"] == "wait"


def test_idle_continuous_start_rejects_a_retained_schedule_with_a_gap() -> None:
    ctx = context((0.2, 0.01, 0.01))
    ctx.ev_target_soc_percent = 50
    ctx.ev_evidence["retained_schedule"] = [
        {"valid_at": ctx.slots[i].valid_at.isoformat(), "physical_power_kw": 6} for i in (0, 2)
    ]
    schedule, evidence = solve(ctx, ev_charging_strategy="continuous")
    assert [item.valid_at for item in schedule.allocations] == [
        NOW + timedelta(minutes=5), NOW + timedelta(minutes=10),
    ]
    assert evidence["start_comparison"]["decision"] == "wait"


def test_idle_start_can_replace_a_retained_more_expensive_start() -> None:
    ctx = context((0.2, 0.1, 0.3))
    ctx.ev_evidence["retained_schedule"] = [{"valid_at": NOW.isoformat(), "physical_power_kw": 6}]
    schedule, evidence = solve(ctx)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=5)
    assert evidence["schedule_change_reason"] == "deferred_idle_start"
    assert evidence["start_comparison"]["reason"] == "ev_wait_lower_cost"


def test_deferral_overrides_an_unjustified_retained_start_with_a_small_schedule_saving() -> None:
    ctx = context((0.09, 0.5, 0.1, 0.2))
    ctx.ev_target_soc_percent = 50
    ctx.ev_evidence["retained_schedule"] = [
        {"valid_at": slot.valid_at.isoformat(), "physical_power_kw": 6} for slot in ctx.slots[:2]
    ]
    schedule, evidence = solve(ctx, ev_charging_strategy="split")
    assert [item.valid_at for item in schedule.allocations] == [
        NOW + timedelta(minutes=10), NOW + timedelta(minutes=15),
    ]
    assert evidence["schedule_change_reason"] == "deferred_idle_start"
    assert evidence["start_comparison"]["start_now_saving_min"] == pytest.approx(-0.145)
    assert evidence["start_comparison"]["reason"] == "ev_wait_lower_cost"


def test_idle_search_refines_an_immediate_candidate_after_a_partial_current_slot() -> None:
    ctx = context((0.13, 0.20, 0.02, 0.26))
    ctx.created_at = NOW + timedelta(minutes=1)
    ctx.ev_target_soc_percent = 50

    schedule, evidence = solve(ctx, ev_charging_strategy="split")

    assert [item.valid_at for item in schedule.allocations] == [
        NOW, NOW + timedelta(minutes=10), NOW + timedelta(minutes=15),
    ]
    comparison = evidence["start_comparison"]
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(0.088)
    assert comparison["wait"]["estimated_cost"] == pytest.approx(0.11)


def test_start_comparison_reports_the_retained_start_that_will_be_sent() -> None:
    ctx = context((0.08, 0.21, 0.10, 0.30))
    ctx.ev_target_soc_percent = 50
    ctx.ev_evidence["retained_schedule"] = [
        {"valid_at": slot.valid_at.isoformat(), "physical_power_kw": 6} for slot in ctx.slots[:2]
    ]
    schedule, evidence = solve(ctx, ev_charging_strategy="split")
    assert [item.valid_at for item in schedule.allocations] == [NOW, NOW + timedelta(minutes=5)]
    assert evidence["schedule_change_reason"] == "saving_below_schedule_change_threshold"
    comparison = evidence["start_comparison"]
    assert comparison["start_now"]["estimated_cost"] == pytest.approx(0.145)
    assert comparison["start_now"]["conservative_completion"] == (NOW + timedelta(minutes=10)).isoformat()
    assert comparison["start_now_saving_min"] == pytest.approx(0.01)


def test_band_rates_integrate_across_boundaries():
    ctx = context()
    ctx.ev_evidence["performance"] = {
        "aggregate": {"minutes": 60, "soc_per_kwh": 10},
        "bands": {"80": {"sessions": 3, "minutes": 60, "soc_per_kwh": 5}},
    }
    curve = _charge_curve(ctx, 10).bands
    assert _charge_interval(curve, 79, 100, 1, 1, expected=True)[0] == pytest.approx(84.5)
    assert _charge_interval(curve, 99, 100, 10, 1)[0] == 100
    ctx.ev_evidence["performance"]["bands"]["80"]["sessions"] = 2
    assert _charge_interval(_charge_curve(ctx, 10).bands, 80, 100, 1, 1, expected=True)[0] == 90


def test_forecast_gap_distinguished_from_capacity_shortfall():
    ctx = context((0.1, None))
    ctx.ev_target_soc_percent = 90
    schedule, evidence = solve(ctx)
    assert schedule.infeasible
    assert evidence["search_status"] == "forecast_coverage_insufficient"
    ctx.slots[1].import_price = 0.1
    schedule, evidence = solve(ctx)
    assert evidence["search_status"] == "capacity_or_price_shortfall"


def test_maximum_horizon_is_bounded_and_deterministic():
    ctx = context(tuple(0.1 + (i % 24) / 100 for i in range(576)))
    ctx.ev_target_soc_percent = 90
    start = perf_counter()
    first = solve(ctx, ev_charging_strategy="adaptive")
    assert perf_counter() - start < 5
    second = solve(ctx, ev_charging_strategy="adaptive")
    assert first == second
    assert first[1]["candidate_evaluations"] <= 2000
    assert not first[0].infeasible


@pytest.mark.parametrize("value", [None, True, "bad", float("nan"), float("inf")])
def test_finite_rejects_invalid(value):
    assert finite(value) is None


@pytest.mark.parametrize("unit,factor,minimum,maximum", [("A", 0.75, 6, 32), ("W", 0.001, 1000, 6000), ("kW", 1, 1, 6)])
def test_power_unit_conversion(unit, factor, minimum, maximum):
    cap = power_capability(
        number(unit, low=minimum, high=maximum),
        {"ev_limit_min": minimum, "ev_limit_max": maximum, "ev_voltage": 250, "ev_phases": 3},
    )
    assert cap.kw_per_unit == factor
    assert cap.power(minimum * factor - 0.01) == 0
    assert cap.power(maximum * factor + 1) == pytest.approx(maximum * factor)


@pytest.mark.parametrize(
    "state,options",
    [
        (None, {}),
        (number("watts"), {"ev_limit_min": 1, "ev_limit_max": 6}),
        (number(step=0), {"ev_limit_min": 1, "ev_limit_max": 6}),
        (number(), {"ev_limit_min": 7, "ev_limit_max": 6}),
        (number(), {}),
        (number("A"), {"ev_limit_min": 1, "ev_limit_max": 6, "ev_voltage": 240, "ev_phases": 2}),
    ],
)
def test_invalid_capabilities_are_rejected(state, options):
    assert power_capability(state, options) is None


def test_strategy_migration():
    assert strategy({"ev_continuous_charging": False}) == "split"
    assert strategy({}) == "continuous"
    assert strategy({"ev_charging_strategy": "adaptive"}) == "adaptive"


def test_measured_units_and_staleness():
    state = SimpleNamespace(state="7000", attributes={"unit_of_measurement": "W"}, last_updated=NOW)
    assert measured(state, NOW, "power") == 7
    assert measured(state, NOW + timedelta(minutes=11), "power") is None
    assert measured(None, NOW, "power") is None
    state.attributes["unit_of_measurement"] = "Wh"
    assert measured(state, NOW, "energy") == 7
    state.state = "unknown"
    assert measured(state, NOW, "energy") is None


def sample(at=NOW, **values):
    return {
        "identity": [None] * 5 + [6, 1, 6, 250, 1],
        "at": at.isoformat(),
        "soc": 40,
        "connected": True,
        "charging": True,
        "power_kw": 6,
        "energy_kwh": 0,
        "energy_reported_at": at.isoformat(),
        "power_mapped": True,
        "price": 0.5,
        "normal_ceiling": 0.2,
        **values,
    }


def test_session_budget_survives_restart_and_unknown_disconnect():
    record = update_ev_telemetry({}, sample(), reserved_kw=6)
    record = update_ev_telemetry(
        record, sample(NOW + timedelta(minutes=5), connected=None, soc=45, energy_kwh=0.5), reserved_kw=6
    )
    assert record["emergency_spend"] == pytest.approx(0.15)
    changed = sample(NOW + timedelta(minutes=10), connected=None)
    changed["identity"] = ["changed"] * 10
    record = update_ev_telemetry(record, changed)
    assert record["emergency_spend"] >= 0.15
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=15), connected=False, charging=False))
    assert record["emergency_spend"] == 0


def test_measured_session_training_and_stall():
    record = update_ev_telemetry({}, sample(), reserved_kw=6)
    for index in range(1, 13):
        record = update_ev_telemetry(
            record, sample(NOW + timedelta(minutes=5 * index), soc=40 + index, energy_kwh=0.5 * index), reserved_kw=6
        )
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=65), charging=False, energy_kwh=6, soc=52))
    aggregate = record["performance"]["aggregate"]
    assert aggregate["minutes"] == 60
    assert aggregate["soc_per_kwh"] == pytest.approx(2)
    assert aggregate["sessions"] == 1
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=70), power_kw=0))
    assert record["delivery_status"] == "stalled"
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=75), power_kw=None, energy_kwh=None))
    assert record["delivery_status"] == "unavailable"


def test_bounded_search_retains_feasible_candidate_when_budget_exhausts(monkeypatch):
    from custom_components.ha_energy_planner import ev_optimization

    monkeypatch.setattr(ev_optimization, "MAX_EVALUATIONS", 2)
    schedule, evidence = solve(context((0.4, 0.1, 0.2, 0.3)))
    assert not schedule.infeasible
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["candidate_evaluations"] == 2


def test_stale_and_off_step_retained_setpoints_are_revalidated():
    for retained_power in (7, 2, 3.2):
        ctx = context()
        ctx.ev_evidence["retained_schedule"] = [{"valid_at": NOW.isoformat(), "physical_power_kw": retained_power}]
        if retained_power == 3.2:
            ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
        schedule, evidence = solve(ctx)
        assert not schedule.infeasible
        assert evidence["schedule_change_reason"] == "candidate_selected"


def test_adaptive_dwell_retains_safe_current_state_but_not_a_missed_deadline():
    ctx = context((0.1, 0.2, 0.3, 0.4))
    ctx.ev_evidence["last_transition_at"] = NOW.isoformat()
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive")
    assert schedule.allocations[0].valid_at > NOW
    assert evidence["schedule_change_reason"] == "minimum_dwell_active"
    ctx.ev_target_soc_percent = 60
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive")
    assert not schedule.infeasible
    assert schedule.allocations[0].valid_at == NOW


def test_gap_coverage_and_expired_battery_slots():
    ctx = context((0.2, 0.1, 0.3, 0.4))
    ctx.slots[1].valid_at += timedelta(minutes=2)
    ctx.ev_target_soc_percent = 90
    assert solve(ctx)[1]["search_status"] == "forecast_coverage_insufficient"
    ctx.current_enphase_profile = ctx.enphase_self_consumption_profile = "self"
    ctx.current_battery_soc_percent = 30
    ctx.created_at += timedelta(minutes=6)
    schedule, evidence = solve(ctx)
    assert evidence["battery_cost_reason"] == "observed_profile_simulation"
    assert all(a.valid_at >= NOW + timedelta(minutes=5) for a in schedule.allocations)


def test_measured_delivery_changes_duration_and_reports_zero_delivery():
    ctx = context()
    ctx.ev_evidence["performance"] = {
        "aggregate": {
            "minutes": 60,
            "soc_per_kwh": 10,
            "delivery_fraction": 0.5,
        }
    }
    soc, energy, hours = _charge_interval(_charge_curve(ctx, 10).bands, 40, 45, 6, 1 / 12, expected=True)
    assert soc == 42.5 and energy == 0.25 and hours == pytest.approx(1 / 12)
    ctx.ev_evidence["performance"]["aggregate"]["delivery_fraction"] = 0
    assert _charge_interval(_charge_curve(ctx, 10).bands, 40, 45, 6, 1 / 12) == (40, 0, 0)


def test_legacy_unordered_session_count_preserves_delivery_fraction():
    ctx = context()
    ctx.ev_evidence["performance"] = {
        "bands": {"0": {"sessions": float("nan"), "minutes": 60, "delivery_fraction": 0.4}},
    }
    soc, energy, hours = _charge_interval(_charge_curve(ctx, 10).bands, 40, 45, 6, 1 / 12)
    assert (soc, energy, hours) == pytest.approx((42, 0.2, 1 / 12))


@pytest.mark.parametrize("legacy_band", [None, {"sessions": None, "minutes": 0}, {"sessions": 3, "minutes": None}])
def test_malformed_unreached_charge_band_cannot_abort_schedule(legacy_band):
    ctx = context()
    bands = {"0": {"sessions": 3, "minutes": 60, "soc_per_kwh": 10, "delivery_fraction": 0.8}}
    ctx.ev_evidence["performance"] = {"bands": bands}
    expected = solve(ctx, ev_charging_strategy="split")
    assert expected[1]["search_status"] == "valid_schedule"
    bands["90"] = legacy_band
    assert solve(ctx, ev_charging_strategy="split") == expected


def test_variable_search_preserves_physics_across_diverse_cost_and_solar_shapes():
    import random

    randomizer = random.Random(17)
    for _ in range(80):
        count = randomizer.choice((6, 12, 24))
        ctx = context(tuple(randomizer.choice((-0.1, 0.05, 0.2, 0.8)) for _ in range(count)))
        ctx.ev_target_soc_percent = randomizer.choice((43, 45, 48, 52, 60))
        for slot in ctx.slots:
            slot.pv_forecast_kw = randomizer.choice((0, 2, 4, 8))
            slot.baseline_load_forecast_upper_kw = randomizer.choice((1, 3, 5, 8))
            slot.carbon_intensity_g_per_kwh = randomizer.choice((10, 100, 500))
        ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
        schedule, evidence = solve(ctx, ev_charging_strategy="adaptive", max_daily_ev_actions=0)
        assert evidence["candidate_evaluations"] <= 2000
        assert sum(a.added_soc_percent for a in schedule.allocations) <= ctx.ev_target_soc_percent - 40 + 1e-6
        for allocation in schedule.allocations:
            slot = next(s for s in ctx.slots if s.valid_at == allocation.valid_at)
            physical = evidence["physical_power_by_time"][slot.valid_at.isoformat()]
            assert physical <= 10 - slot.baseline_load_forecast_upper_kw + slot.pv_forecast_kw + 1e-6
            assert physical == int(physical)
            assert allocation.charge_kw <= physical + 1e-6


def test_power_fallback_and_energy_counter_reset_do_not_invent_learning():
    record = update_ev_telemetry({}, sample(energy_kwh=None), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), soc=41, energy_kwh=None), reserved_kw=6)
    assert record["pending"]["aggregate"]["energy"] == pytest.approx(0.5)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=6), charging=False), reserved_kw=6)
    assert record["performance"]["aggregate"]["soc_per_kwh"] == pytest.approx(2)
    record = update_ev_telemetry({}, sample(energy_kwh=10), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), soc=41, energy_kwh=0), reserved_kw=6)
    assert not record.get("pending")
    record["pending"] = {"aggregate": {"energy": 0.1, "gain": 0, "minutes": 1}}
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=6), charging=False))
    assert not record.get("performance", {}).get("aggregate")


def test_unknown_battery_profile_uses_conservative_supported_scenarios():
    ctx = context()
    ctx.current_enphase_profile = "opaque AI"
    ctx.enphase_self_consumption_profile = "self"
    ctx.enphase_full_backup_profile = "backup"
    ctx.current_battery_soc_percent = 70
    schedule, evidence = solve(ctx)
    assert not schedule.infeasible
    assert evidence["battery_cost_reason"] == "uncertain_profile_conservative_scenarios"


def test_corrupt_spend_and_incompatible_learning_never_grant_new_budget():
    for record in (
        {"version": 99, "emergency_spend": 2},
        {"version": 1, "emergency_spend": "bad", "performance": [], "pending": [], "last_sample": []},
        {"version": 1, "budget_uncertain": True},
    ):
        updated = update_ev_telemetry(record, sample())
        assert updated["budget_uncertain"]
    ctx = context((0.4,))
    ctx.ev_evidence["budget_uncertain"] = True
    assert solve(
        ctx,
        ev_price_limit_enabled=True,
        ev_max_import_price=0.2,
        ev_price_policy="departure_priority",
        ev_emergency_price=1,
        ev_emergency_budget=5,
    )[0].infeasible


def test_active_stall_does_not_credit_configured_power_in_current_slot():
    ctx = context((0.1, 0.2, 0.3))
    ctx.ev_charging = True
    ctx.ev_evidence["delivery_status"] = "stalled"
    schedule, evidence = solve(ctx)
    assert all(a.added_soc_percent == 0 for a in schedule.allocations if a.valid_at == NOW)
    assert evidence["conservative_completion"] == (NOW + timedelta(minutes=10)).isoformat()


def test_planner_emits_safe_physical_limit_for_active_manual_continuation():
    from custom_components.ha_energy_planner.planner import DryRunPlanner

    ctx = context()
    ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    planner = DryRunPlanner({**DEFAULT_OPTIONS, "ev_charge_rate_kw": 6})
    evidence = {"physical_power_by_time": {}}
    assert planner._ev_power_command(ctx, evidence, True)["power_limit"]["value"] == 6
    evidence["physical_power_by_time"][NOW.isoformat()] = 3
    assert planner._ev_power_command(ctx, evidence, True)["power_limit"]["physical_power_kw"] == 3
    evidence["physical_power_by_time"][NOW.isoformat()] = 0
    assert planner._ev_power_command(ctx, evidence, True) == {}


@pytest.mark.parametrize(("budget", "expected_indices"), [(None, (4, 5, 6)), (32, (0, 1, 2))])
def test_block_move_respects_action_and_evaluation_limits(
    budget: int | None, expected_indices: tuple[int, ...], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from custom_components.ha_energy_planner import ev_optimization

    ctx = context((5, 5, 5, 9, 3, 3, 3, 9, 0, 9, 0, 9))
    ctx.ev_target_soc_percent = 55
    ctx.ev_charging = None
    if budget is not None:
        monkeypatch.setattr(ev_optimization, "MAX_EVALUATIONS", budget)
    schedule, evidence = solve(ctx, ev_charging_strategy="split", max_daily_ev_actions=2)
    assert [a.valid_at for a in schedule.allocations] == [NOW + timedelta(minutes=5 * i) for i in expected_indices]
    assert evidence["planned_transitions"] == 2
    if budget is not None:
        assert evidence["candidate_evaluations"] == budget


def test_positive_but_insufficient_emergency_budget_cannot_buy_a_full_slot():
    schedule, evidence = solve(
        context((0.4,)),
        ev_price_limit_enabled=True,
        ev_max_import_price=0.2,
        ev_price_policy="departure_priority",
        ev_emergency_price=0.5,
        ev_emergency_budget=0.01,
    )
    assert schedule.infeasible
    assert evidence["planned_emergency_extra"] <= 0.01


def test_adaptive_future_pauses_prefer_dwell_without_sacrificing_readiness():
    ctx = context((0.01, 1, 0.01, 1, 0.01, 1, 1, 1))
    ctx.ev_target_soc_percent = 55
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive", max_daily_ev_actions=0)
    assert evidence["readiness_dwell_exceptions"] == 0
    assert not schedule.infeasible


@pytest.mark.parametrize("variable", [False, True])
def test_full_horizon_battery_economics_stays_within_execution_budget(monkeypatch, variable):
    ctx = context(tuple(0.1 + (i % 24) / 100 for i in range(576)), pv=2)
    ctx.ev_target_soc_percent = 90
    ctx.current_battery_soc_percent = 60
    ctx.current_enphase_profile = ctx.enphase_self_consumption_profile = "self"
    if variable:
        ctx.ev_evidence["power_capability"] = power_capability(number(), {"ev_limit_min": 1, "ev_limit_max": 6})
    prepare = Mock(wraps=ChargeEconomics.from_slot)
    monkeypatch.setattr(ChargeEconomics, "from_slot", prepare)
    started = perf_counter()
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive", max_daily_ev_actions=0)
    assert perf_counter() - started < 5
    assert evidence["candidate_evaluations"] <= 2000
    assert prepare.call_count == len(ctx.slots)
    assert not schedule.infeasible


def test_cross_band_measurements_only_update_aggregate():
    record = update_ev_telemetry({}, sample(soc=59, energy_kwh=0), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), soc=61, energy_kwh=0.5), reserved_kw=6)
    assert set(record["pending"]) == {"aggregate"}


def test_duplicate_retained_candidate_still_enforces_both_savings_thresholds():
    ctx = context((0.5, 0.4, 0.1))
    retained = NOW + timedelta(minutes=5)
    ctx.ev_evidence["retained_schedule"] = [{"valid_at": retained.isoformat(), "physical_power_kw": 6}]
    schedule, evidence = solve(ctx)
    assert schedule.allocations[0].valid_at == retained
    assert evidence["schedule_change_reason"] == "saving_below_schedule_change_threshold"
    assert evidence["retained_schedule_saving"] == pytest.approx(0.15)
    assert solve(ctx, ev_schedule_min_saving=0.1)[0].allocations[0].valid_at == NOW + timedelta(minutes=10)


def test_adaptive_active_charger_has_incumbent_even_without_stored_schedule():
    ctx = context((0.4, 0.1, 0.2))
    ctx.ev_charging = True
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive")
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["schedule_change_reason"] == "saving_below_schedule_change_threshold"


@pytest.mark.parametrize(("before_kw", "after_kw", "gain", "expected"), [
    (6, 6, 1, 0.12),
    (6, 0, 0, 0.04),
    (0, 6, 0, 0.12),
    (None, None, 1, 0.12),
    (0, 0, 0, 0),
])
def test_repeated_counter_with_advancing_clock_refunds_only_consistent_zero(before_kw, after_kw, gain, expected):
    record = update_ev_telemetry({}, sample(energy_kwh=100, power_kw=before_kw), reserved_kw=6)
    record["command_exposure"] = {"at": NOW.isoformat(), "cost_per_hour": 2.4}
    for minute in (1, 2, 3):
        record = update_ev_telemetry(
            record, sample(NOW + timedelta(minutes=minute), soc=40 + minute * gain,
                           energy_kwh=100, power_kw=after_kw), reserved_kw=6,
        )
    assert record["emergency_spend"] == pytest.approx(expected)


def test_metered_spending_settles_aligned_energy_at_observed_price_without_solar_credit():
    record = update_ev_telemetry({}, sample(energy_kwh=0, price=0.4, normal_ceiling=0.2), reserved_kw=6)
    record["command_exposure"] = {"at": NOW.isoformat(), "cost_per_hour": 3}
    record["emergency_spend"] = 0.1
    updated = update_ev_telemetry(
        record, sample(NOW + timedelta(minutes=5), soc=41, energy_kwh=0.5, price=0.4, normal_ceiling=0.2), reserved_kw=6
    )
    assert updated["emergency_spend"] == pytest.approx(0.2)
    assert updated["spending_source"] == "measured_energy_conservative_grid"
    record["last_sample"]["energy_kwh"] = 1
    conservative = update_ev_telemetry(
        record, sample(NOW + timedelta(minutes=5), soc=41, energy_kwh=0.5, price=0.4, normal_ceiling=0.2), reserved_kw=6
    )
    assert conservative["emergency_spend"] == pytest.approx(0.35)


def test_mature_band_in_simulation_and_unavailable_opaque_battery_evidence():
    ctx = context()
    ctx.ev_evidence["performance"] = {"bands": {"0": {"sessions": 3, "minutes": 60, "soc_per_kwh": 10}}}
    assert not solve(ctx)[0].infeasible
    ctx.current_enphase_profile = "opaque"
    ctx.enphase_self_consumption_profile = "self"
    assert solve(ctx)[1]["battery_cost_reason"] == "battery_profile_or_model_unavailable"
    ctx.ev_target_soc_percent = 90
    ctx.ev_evidence["last_transition_at"] = (NOW - timedelta(hours=1)).isoformat()
    assert solve(ctx, ev_charging_strategy="adaptive")[0].infeasible


def test_energy_only_feedback_detects_stalls():
    record = update_ev_telemetry({}, sample(power_kw=None, power_mapped=False, energy_mapped=True), reserved_kw=6)
    record = update_ev_telemetry(
        record, sample(NOW + timedelta(minutes=5), power_kw=None, power_mapped=False, energy_mapped=True), reserved_kw=6
    )
    assert record["delivery_status"] == "stalled"
    record = update_ev_telemetry(
        record,
        sample(NOW + timedelta(minutes=6), power_kw=None, energy_kwh=None, power_mapped=False, energy_mapped=True),
        reserved_kw=6,
    )
    assert record["delivery_status"] == "unavailable"


def test_review_normal_price_block_prevents_unnecessary_emergency_spend():
    ctx = context((0.01, 1, 0.01, 1, 0.2, 0.2, 0.2, 1, 0.01, 1, 0.01, 1))
    ctx.ev_target_soc_percent = 55
    schedule, evidence = solve(ctx, ev_charging_strategy="split", max_daily_ev_actions=2,
                               ev_price_limit_enabled=True, ev_max_import_price=0.3,
                               ev_price_policy="departure_priority", ev_emergency_price=2, ev_emergency_budget=5,
                               ev_readiness_buffer_minutes=45)
    assert not schedule.infeasible
    assert evidence["planned_emergency_extra"] == 0
    assert [a.valid_at for a in schedule.allocations] == [NOW + timedelta(minutes=5*i) for i in (4, 5, 6)]


def test_review_old_meter_report_never_refunds_commanded_spending():
    record = update_ev_telemetry({}, sample(energy_kwh=0, energy_reported_at=NOW.isoformat(),
                                           price=0.4, normal_ceiling=0.2), reserved_kw=6)
    record["command_exposure"] = {"at": NOW.isoformat(), "cost_per_hour": 3}
    updated = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), energy_kwh=0,
                                               energy_reported_at=NOW.isoformat(),
                                               price=0.4, normal_ceiling=0.2), reserved_kw=6)
    assert updated["emergency_spend"] == pytest.approx(0.25)


def test_review_reduced_setpoint_is_not_learned_as_charger_underperformance():
    record = update_ev_telemetry({}, sample(commanded_kw=3, power_kw=3), reserved_kw=3)
    for index in range(1, 13):
        record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=index*5), commanded_kw=3,
                                                   power_kw=3, energy_kwh=index*0.25, soc=40+index), reserved_kw=3)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=65), charging=False), reserved_kw=3)
    assert record["performance"]["aggregate"]["delivery_fraction"] == 1


def test_metered_spending_retains_the_unobserved_tail_and_staggered_learning():
    record = update_ev_telemetry({}, sample(energy_kwh=0, commanded_kw=6,
        energy_reported_at=(NOW - timedelta(minutes=1)).isoformat(), price=0.4, normal_ceiling=0.2), reserved_kw=6)
    record["command_exposure"] = {"at": NOW.isoformat(), "cost_per_hour": 3}
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), energy_kwh=0.2, soc=42,
        energy_reported_at=(NOW + timedelta(minutes=4)).isoformat(), price=0.4, normal_ceiling=0.2), reserved_kw=6)
    assert record["emergency_spend"] == pytest.approx(0.09)
    assert record["pending"]["aggregate"]["energy"] == pytest.approx(0.2)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=10), energy_kwh=0.2, soc=42,
        energy_reported_at=(NOW + timedelta(minutes=4)).isoformat(), price=0.4, normal_ceiling=0.2), reserved_kw=6)
    assert record["emergency_spend"] == pytest.approx(0.34)


def test_retained_window_cannot_interrupt_an_active_continuous_session():
    ctx = context((0.4, 0.1, 0.2))
    ctx.ev_charging = True
    ctx.ev_evidence["retained_schedule"] = [
        {"valid_at": ctx.slots[1].valid_at.isoformat(), "physical_power_kw": 6}]
    schedule, _ = solve(ctx, ev_charging_strategy="continuous")
    assert schedule.allocations[0].valid_at == NOW


@pytest.mark.parametrize("selected_strategy", ["split", "adaptive"])
def test_low_price_force_current_applies_to_every_candidate(selected_strategy):
    ctx = context((0.2, 0.1, 0.3))
    schedule, _ = optimise_ev(
        ctx, {**DEFAULT_OPTIONS, "ev_charging_strategy": selected_strategy, "ev_readiness_buffer_minutes": 0},
        target=45, ready_by=NOW + timedelta(minutes=15), earliest_start=NOW,
        charge_rate_kw=6, soc_per_kwh=10, standard=EVChargeSchedule([], 45, 40, 5, True, "test"),
        force_current=True,
    )
    assert schedule.allocations[0].valid_at == NOW


def test_measured_stall_minutes_reduce_learned_session_delivery():
    record = update_ev_telemetry({}, sample(power_kw=0), reserved_kw=6)
    for index in range(1, 13):
        delivered = max(index - 6, 0) * 0.5
        record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=index*5),
            power_kw=0 if index <= 6 else 6, energy_kwh=delivered, soc=40+delivered*5), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=65), charging=False), reserved_kw=6)
    aggregate = record["performance"]["aggregate"]
    assert aggregate["minutes"] == pytest.approx(60)
    assert aggregate["delivery_fraction"] == pytest.approx(0.5)


@pytest.mark.parametrize("minutes, expected", [(5, "configured_or_recorder_calibration"), (60, "measured")])
def test_charging_model_source_requires_sufficient_observations(minutes, expected):
    ctx = context()
    ctx.ev_evidence["performance"] = {"aggregate": {"minutes": minutes, "soc_per_kwh": 8,
                                                    "delivery_fraction": 1}}
    assert solve(ctx)[1]["charging_model_source"] == expected


def test_zero_energy_with_soc_jump_is_not_a_valid_stall_interval():
    record = update_ev_telemetry({}, sample(power_kw=0), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), power_kw=0, soc=45), reserved_kw=6)
    assert not record["pending"]


def test_daylight_preference_cannot_displace_a_cheaper_retained_night_window():
    from custom_components.ha_energy_planner.models import DaylightWindow

    ctx = context((0.01, 0.4, 0.4))
    ctx.daylight_windows = [DaylightWindow(NOW + timedelta(minutes=5), NOW + timedelta(minutes=10))]
    ctx.ev_evidence["retained_schedule"] = [
        {"valid_at": NOW.isoformat(), "physical_power_kw": 6}]
    schedule, evidence = solve(ctx, ev_charging_strategy="split", ev_daylight_lowest_cost_charging_enabled=True)
    assert schedule.allocations[0].valid_at == NOW
    assert evidence["modelled_incremental_cost"] == pytest.approx(0.005)


@pytest.mark.parametrize("strategy", ["continuous", "split", "adaptive"])
def test_daylight_is_an_equal_cost_tie_breaker_not_a_price_override(strategy):
    from custom_components.ha_energy_planner.models import DaylightWindow

    ctx = context((0.09, 0.40, 0.09))
    ctx.daylight_windows = [DaylightWindow(NOW + timedelta(minutes=5), NOW + timedelta(minutes=15))]
    schedule, evidence = solve(ctx, ev_charging_strategy=strategy, ev_daylight_lowest_cost_charging_enabled=True)
    assert schedule.allocations[0].valid_at == NOW + timedelta(minutes=10)
    assert evidence["modelled_incremental_cost"] == pytest.approx(0.045)


@pytest.mark.parametrize("strategy", ["continuous", "split", "adaptive"])
def test_expensive_daylight_remains_available_when_required_for_readiness(strategy):
    from custom_components.ha_energy_planner.models import DaylightWindow

    ctx = context((0.4, 0.09))
    ctx.ev_target_soc_percent = 50
    ctx.daylight_windows = [DaylightWindow(NOW, NOW + timedelta(minutes=5))]
    schedule, _ = solve(ctx, ev_charging_strategy=strategy, ev_daylight_lowest_cost_charging_enabled=True)
    assert not schedule.infeasible
    assert len(schedule.allocations) == 2
    assert schedule.scheduled_soc_percent == 50


def test_current_daylight_can_win_an_equal_cost_idle_comparison() -> None:
    from custom_components.ha_energy_planner.models import DaylightWindow

    ctx = context((0.1, 0.1))
    ctx.daylight_windows = [DaylightWindow(NOW, NOW + timedelta(minutes=5))]

    schedule, evidence = solve(ctx, ev_daylight_lowest_cost_charging_enabled=True)

    assert schedule.allocations[0].valid_at == NOW
    assert evidence["start_comparison"]["reason"] == "ev_start_preferred_by_policy"


@pytest.mark.parametrize("remaining", [0, 1])
def test_action_cap_identifies_otherwise_feasible_schedule_and_recovers(remaining):
    ctx = context()
    ctx.ev_evidence["remaining_actions"] = remaining
    schedule, evidence = solve(ctx, max_daily_ev_actions=4)
    assert schedule.infeasible
    assert not schedule.allocations
    assert evidence["search_status"] == "ev_daily_action_cap_reached"
    assert evidence["remaining_actions"] == remaining
    assert evidence["action_limit"] == 4
    assert evidence["maximum_recoverable_soc"] >= ctx.ev_target_soc_percent
    ctx.ev_evidence["remaining_actions"] = remaining + 6
    schedule, evidence = solve(ctx, max_daily_ev_actions=10)
    assert not schedule.infeasible
    assert evidence["search_status"] == "valid_schedule"


def test_action_cap_does_not_mislabel_physical_shortfall():
    ctx = context((0.1,))
    ctx.ev_target_soc_percent = 100
    ctx.ev_evidence["remaining_actions"] = 0
    schedule, evidence = solve(ctx)
    assert schedule.infeasible
    assert evidence["search_status"] == "capacity_or_price_shortfall"


def test_default_ev_action_limit_is_ten():
    assert DEFAULT_OPTIONS["max_daily_ev_actions"] == 10


@pytest.mark.parametrize("status", ["stalled", "unavailable"])
def test_uncertain_delivery_cannot_make_expensive_continuation_free(status):
    ctx = context((0.24, 0.10, 0.10, 0.10))
    ctx.ev_charging = True
    ctx.ev_evidence["delivery_status"] = status
    schedule, evidence = solve(ctx, ev_charging_strategy="adaptive", ev_schedule_min_saving=0,
                               ev_schedule_min_saving_percent=0, ev_min_dwell_minutes=0)
    assert all(a.valid_at > NOW for a in schedule.allocations)
    assert NOW.isoformat() not in evidence["physical_power_by_time"]
    assert evidence["modelled_incremental_cost"] == pytest.approx(0.05)


def test_positive_power_overrides_unchanged_energy_meter_for_delivery_status():
    record = update_ev_telemetry({}, sample(power_kw=6, energy_kwh=10), reserved_kw=6)
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=1), power_kw=6, energy_kwh=10), reserved_kw=6)
    assert record["delivery_status"] == "observed"


@pytest.mark.parametrize("mode, expected", [
    ("self_consumption", [0.14966666666666667, 0.3925, 0.0825000000000001]),
    ("backup", [0.149, 0.39249999999999996, 0.08250000000000006]),
])
def test_prepared_battery_candidates_match_reference_and_reset_storage(mode, expected):
    ctx = context((0.1, -0.2, 0.5, 0.3, 0.1), pv=2)
    ctx.created_at += timedelta(minutes=7)
    ctx.current_battery_soc_percent = 10
    ctx.slots[2].pv_forecast_kw = 20
    ctx.slots[3].baseline_load_forecast_kw = 15
    ctx.slots[4].projected_hvac_load_kw = 2
    model = _battery_simulator(ctx, DEFAULT_OPTIONS, timedelta(minutes=5), mode)
    assert model.cost is not None
    assert model.terminal_value == pytest.approx(0.2846049894151541, abs=1e-12)
    draws = [
        {},
        {0: _EVDraw(10, 5 / 60), 1: _EVDraw(0.2, 3 / 60), 2: _EVDraw(0.4, 5 / 60), 3: _EVDraw(0.8, 5 / 60)},
        {1: _EVDraw(0.7, 3 / 60), 4: _EVDraw(0.5, 5 / 60)},
    ]
    # Reference values captured from the original per-candidate simulator.
    # Include elapsed/partial slots, negative prices, reserve, solar and HVAC.
    for index in (0, 1, 2, 1, 0):
        assert model.cost(draws[index]) == pytest.approx(expected[index], abs=1e-12)

    class CountedDraws(dict):
        def get(self, index, default=None):
            inspected.append(index)
            return super().get(index, default)

    inspected = []
    late_draw = {3: _EVDraw(0.4, 2.5 / 60)}
    assert model.cost(CountedDraws(late_draw)) == model.cost(late_draw)
    assert inspected == [3, 4]
    assert model.cost(CountedDraws({5: _EVDraw(4.0, 5 / 60)})) == model.cost({})
    assert inspected == [3, 4]


def test_split_current_intervals_cannot_double_count_ev_energy():
    from custom_components.ha_energy_planner.ev import allocate_least_cost_charging

    ctx = context((.1, .1))
    ctx.slots[0].end_at = NOW + timedelta(minutes=2)
    ctx.slots[1].valid_at = NOW + timedelta(minutes=2)
    ctx.slots[1].end_at = NOW + timedelta(minutes=5)
    schedule, evidence = solve(ctx)
    assert schedule.scheduled_soc_percent == pytest.approx(45)
    intervals = list(evidence['allocation_intervals'].values())
    assert sum(row['energy_kwh'] for row in intervals) == pytest.approx(.5)
    assert intervals[0]['interval_end'] == intervals[1]['interval_start']
    assert evidence['modelled_incremental_cost'] == pytest.approx(.05)
    legacy = allocate_least_cost_charging(ctx.slots, current_soc_percent=40, target_soc_percent=45,
        ready_by=NOW + timedelta(minutes=5), charge_rate_kw=6, soc_per_kwh=10,
        interval_minutes=5, continuous=True)
    assert len(legacy.allocations) == 2
    assert legacy.scheduled_soc_percent == pytest.approx(45)


@pytest.mark.parametrize('force_current', [True, False])
def test_continuous_pre_window_partial_slot_keeps_enough_future_capacity(force_current):
    from custom_components.ha_energy_planner.ev import allocate_least_cost_charging

    ctx = context((.1, .1, .1))
    ctx.slots[0].end_at = NOW + timedelta(minutes=2)
    ctx.slots[1].valid_at = NOW + timedelta(minutes=2)
    ctx.slots[1].end_at = NOW + timedelta(minutes=5)
    ctx.slots[2].valid_at = NOW + timedelta(minutes=5)
    ctx.slots[2].end_at = NOW + timedelta(minutes=10)
    schedule = allocate_least_cost_charging(ctx.slots, current_soc_percent=40, target_soc_percent=45,
        ready_by=NOW + timedelta(minutes=10), earliest_start=NOW + timedelta(minutes=2),
        charge_rate_kw=6, soc_per_kwh=10, interval_minutes=5, continuous=True,
        force_current=force_current, continue_current=not force_current)
    assert not schedule.infeasible
    assert schedule.scheduled_soc_percent == 45
    assert len(schedule.allocations) == 2


@pytest.mark.parametrize("status,refused,inactive", [
    ("SUSPENDED_EV", True, False), ("SuspendedEV", True, False),
    ("SUSPENDED_EVSE", False, False), ("SuspendedEVSE", False, False),
    ("faulted", False, False), ("unknown", False, None), ("unavailable", False, False),
])
def test_vehicle_refusal_normalization(status, refused, inactive):
    from custom_components.ha_energy_planner.ev import ev_charging_state, ev_vehicle_suspended
    assert ev_vehicle_suspended(status) is refused
    assert ev_charging_state(status) is inactive


def test_refusal_persists_after_compensation_without_learning_target_completion():
    import json
    record = update_ev_telemetry({}, sample(charging=False, vehicle_suspended=True, soc=79, target_soc=80))
    assert record["vehicle_suspended"]
    record = json.loads(json.dumps(record))
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), charging=False,
                                               soc=79, target_soc=80, power_kw=0))
    assert record["vehicle_suspended"]
    assert record["last_sample"]["soc"] == 79
    assert not record.get("performance", {}).get("aggregate")
    assert record["vehicle_refusal"]["target_soc"] == 80


@pytest.mark.parametrize("change", ["disconnect", "charging", "target", "topology"])
def test_refusal_reset_requires_session_vehicle_or_intent_evidence(change):
    record = update_ev_telemetry({}, sample(charging=False, vehicle_suspended=True, target_soc=80))
    updates = {"disconnect": {"connected": False}, "charging": {"charging": True},
               "target": {"target_soc": 90}, "topology": {"identity": ["new", None, None, None, None, 6, 1, 6, 250, 1]}}
    next_sample = sample(NOW + timedelta(minutes=5), **{"charging": False, "target_soc": 80, **updates[change]})
    assert not update_ev_telemetry(record, next_sample)["vehicle_suspended"]


def test_current_refusal_wins_over_target_change_and_disconnected_race():
    record = update_ev_telemetry({}, sample(charging=False, vehicle_suspended=True, target_soc=80))
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=5), charging=False,
                                               connected=False, vehicle_suspended=True, target_soc=90))
    assert record["vehicle_suspended"]
    record = update_ev_telemetry(record, sample(NOW + timedelta(minutes=10), charging=False,
                                               connected=True, target_soc=90))
    assert not record["vehicle_suspended"]


def test_first_confirmation_refusal_does_not_require_performance_identity_or_target():
    from custom_components.ha_energy_planner.ev_telemetry import vehicle_suspension_evidence
    record = {"vehicle_refusal": {"identity": ["vehicle"], "target_soc": None}}
    evidence = vehicle_suspension_evidence(record, sample(charging=False, target_soc=80,
                                                         suspension_identity=["vehicle"]))
    assert evidence["vehicle_suspended"]
