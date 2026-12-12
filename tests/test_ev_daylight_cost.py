"""Regressions for peak-price daylight charging with cheaper ready-by capacity."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ha_energy_planner.const import DEFAULT_OPTIONS
from custom_components.ha_energy_planner.ev import EVChargeAllocation, EVChargeSchedule
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    DaylightWindow,
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
)
from custom_components.ha_energy_planner.plan_presentation import plain_action
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.planner_ev import _daylight_preferred_ev_schedule

NOW = datetime(2026, 10, 21, 8, tzinfo=UTC)  # 19:00 AEDT
READY = datetime(2026, 10, 21, 21, tzinfo=UTC)  # Next morning 08:00 AEDT


def evening():
    slots = []
    for i in range(52):
        at = NOW + timedelta(minutes=15 * i)
        cheap = datetime(2026, 10, 21, 19, 30, tzinfo=UTC) <= at < READY
        slots.append(DecisionSlot(at, 0.093 if cheap else 0.40, 0.05, 0, 1))
    return DecisionContext(
        NOW, "peak-price", slots, None, 72, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
        ev_connected=True, ev_charging=False, ev_target_soc_percent=80, ev_ready_by="08:00",
        local_timezone="Australia/Melbourne", daylight_windows=[
            DaylightWindow(NOW - timedelta(hours=10), NOW + timedelta(minutes=45)),
            DaylightWindow(READY - timedelta(hours=1, minutes=30), READY + timedelta(hours=12)),
        ],
    )


def action(ctx, mode="adaptive", **overrides):
    options = {**DEFAULT_OPTIONS, "planner_enabled": True, "dry_run": False,
               "ev_charging_strategy": mode, "ev_daylight_lowest_cost_charging_enabled": True,
               "planning_interval_minutes": 15, "ev_earliest_start": "None",
               "ev_charge_rate_kw": 7, "ev_soc_per_kwh": 1.1825, "max_daily_ev_actions": 0,
               **overrides}
    return next(a for a in DryRunPlanner(options).create_plan(ctx).actions if a.asset == ActionAsset.EV)


@pytest.mark.parametrize("mode", ["continuous", "split", "adaptive"])
@pytest.mark.parametrize("retained", [False, True])
def test_peak_evening_waits_for_cheaper_morning_even_with_daylight_enabled(mode, retained):
    ctx = evening()
    if retained:
        ctx.ev_evidence["retained_schedule"] = [
            {"valid_at": s.valid_at.isoformat(), "physical_power_kw": 7} for s in ctx.slots[:4]
        ]
    desired = action(ctx, mode).desired_state
    assert desired["charging_required_now"] is False
    assert all(row["import_price"] == 0.093 for row in desired["allocated_slots"])
    assert desired["optimization"]["projected_departure_soc"] == 80
    assert datetime.fromisoformat(desired["optimization"]["conservative_completion"]) <= READY - timedelta(minutes=30)
    assert not desired["infeasible"]


@pytest.mark.parametrize(("case", "starts_now"), [
    ("cheaper_afternoon", False), ("later_capacity_shortfall", True), ("clear_morning_solar_saving", True),
])
def test_saturday_ev_start_comparison(case: str, starts_now: bool) -> None:
    """Replay the observed Saturday forecast shape from an idle charger."""
    first = datetime(2026, 12, 4, 23, tzinfo=UTC)
    now = first + timedelta(minutes=21)
    rows = [
        # Half-hourly import and feed-in rates ($/kWh), Solcast PV (kW).
        (0.0885, 0.0028, 4.4339), (0.0833, -0.0019, 4.3983),
        (0.0467, -0.0145, 4.1691), (0.0450, -0.0160, 4.3987),
        (0.0426, -0.0182, 5.2422), (0.0387, -0.0217, 5.9539),
        (0.0311, -0.0286, 6.1784), (0.0258, -0.0335, 6.1654),
        (0.0250, -0.0342, 6.0172), (0.0262, -0.0331, 5.8335),
        (0.0274, -0.0319, 5.6360), (0.0303, -0.0293, 5.2540),
        (0.3124, 0.0547, 4.8000),
    ]
    slots = []
    for i in range(1, 2 * len(rows)):
        at = first + timedelta(minutes=15 * i)
        price, feed_in, pv = rows[i // 2]
        if case == "clear_morning_solar_saving":
            pv = 9 if i <= 2 else 0
        upper_load = 20 if case == "later_capacity_shortfall" and i >= 11 else 1.1
        slots.append(DecisionSlot(at, price, feed_in, pv, 0.75, baseline_load_forecast_upper_kw=upper_load))
    ctx = DecisionContext(
        now, "saturday-replay", slots, 73, 58, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
        current_enphase_profile="AI Optimisation", ev_connected=True, ev_charging=False,
        ev_target_soc_percent=80, ev_ready_by="08:00", local_timezone="Australia/Melbourne",
        export_limit={"ready": True, "blocks": [{
            "start": (first + timedelta(minutes=30)).isoformat(),
            "end": (first + timedelta(hours=6)).isoformat(),
            "watts": 0,
        }]},
    )
    if case == "clear_morning_solar_saving":
        ctx.current_battery_soc_percent = 100
        ctx.current_enphase_profile = ctx.enphase_full_backup_profile = "Full Backup"
    result = action(ctx, ev_soc_per_kwh=1.3122, ev_daylight_lowest_cost_charging_enabled=False)
    assert result.desired_state["charging_required_now"] is starts_now
    assert not result.desired_state["infeasible"]
    comparison = result.desired_state["start_comparison"]
    assert comparison["start_now"]["start"] == now.isoformat()
    assert comparison["decision"] == ("start_now" if starts_now else "wait")
    if case == "cheaper_afternoon":
        wait = comparison["wait"]
        assert datetime.fromisoformat(wait["start"]) >= first + timedelta(hours=2)
        assert datetime.fromisoformat(wait["conservative_completion"]) <= first + timedelta(hours=6)
        assert wait["estimated_cost"] < comparison["start_now"]["estimated_cost"]
        assert result.desired_state["optimization"]["battery_cost_reason"] == "uncertain_profile_conservative_scenarios"
    elif case == "later_capacity_shortfall":
        assert comparison["reason"] == "ev_wait_schedule_unvalidated"
        assert comparison["wait"]["conservative_completion"] is None
    else:
        assert comparison["reason"] == "ev_start_clear_saving"
        assert comparison["start_now_saving_min"] > 0


def test_solar_export_opportunity_cost_is_not_overridden_by_daylight():
    ctx = evening()
    for slot in ctx.slots[:3]:
        slot.pv_forecast_kw, slot.export_price = 10, 0.35
    desired = action(ctx).desired_state
    assert not desired["charging_required_now"]
    assert all(row["import_price"] == 0.093 for row in desired["allocated_slots"])


def test_export_capped_daylight_can_wait_in_a_slot_outside_the_legacy_seed() -> None:
    rows = [(0.2, -0.10, 7), (0.2, -0.05, 7), (0.4, 0.05, 0)]
    window_end = NOW + timedelta(minutes=10)
    ctx = DecisionContext(
        NOW, "daylight-cap", [
            DecisionSlot(NOW + timedelta(minutes=5 * index), import_price, export_price, pv, 0.0)
            for index, (import_price, export_price, pv) in enumerate(rows)
        ],
        None, 40, OccupancyState.OCCUPIED, InputHealth.HEALTHY,
        ev_connected=True, ev_charging=False, ev_target_soc_percent=45, ev_ready_by="08:15",
        daylight_windows=[DaylightWindow(NOW, window_end)],
        export_limit={"ready": True, "blocks": [{
            "start": NOW.isoformat(), "end": window_end.isoformat(), "watts": 0,
        }]},
    )

    planned = action(
        ctx, planning_interval_minutes=5, ev_earliest_start="08:10",
        ev_charge_rate_kw=6, ev_soc_per_kwh=10, ev_readiness_buffer_minutes=0,
    )

    comparison = planned.desired_state["start_comparison"]
    assert comparison["decision"] == "wait"
    assert comparison["wait"]["start"] == (NOW + timedelta(minutes=5)).isoformat()
    assert comparison["start_now"]["estimated_cost"] == comparison["wait"]["estimated_cost"] == 0
    assert planned.desired_state["daylight_lowest_cost"]["daylight_candidate_cost"] == 0


@pytest.mark.parametrize("mode", ["continuous", "split", "adaptive"])
@pytest.mark.parametrize("late_capacity", [False, True])
def test_daylight_survives_seed_cost_comparison_until_physical_readiness_is_checked(mode, late_capacity):
    ctx = evening()
    ctx.ev_target_soc_percent = 73
    ctx.slots[0].import_price = 0.35
    ctx.daylight_windows = ctx.daylight_windows[:1]
    for slot in ctx.slots[3:]:
        if not late_capacity or slot is not ctx.slots[-1]:
            slot.baseline_load_forecast_upper_kw = 20
    desired = action(ctx, mode, ev_earliest_start="23:00").desired_state
    daylight = desired["daylight_lowest_cost"]
    assert not desired["infeasible"]
    assert desired["charging_required_now"]
    assert daylight["selected"]
    assert daylight["daylight_candidate_cost"] > daylight["ready_by_candidate_cost"]
    assert datetime.fromisoformat(desired["optimization"]["conservative_completion"]) <= READY - timedelta(minutes=30)
    assert desired["optimization"]["projected_departure_soc"] == 73


def test_partial_daylight_seed_is_displaced_when_cheaper_night_can_finish():
    ctx = evening()
    ctx.daylight_windows = ctx.daylight_windows[:1]
    desired = action(ctx, "split", ev_earliest_start="23:00").desired_state
    daylight = desired["daylight_lowest_cost"]
    assert not daylight["selected"]
    assert daylight["reason"] == "ev_daylight_candidate_not_selected"
    assert daylight["daylight_candidate_cost"] > daylight["ready_by_candidate_cost"]
    assert not desired["charging_required_now"]
    assert all(row["import_price"] == 0.093 for row in desired["allocated_slots"])


def test_daylight_selection_evidence_tracks_capacity_revalidation():
    ctx = evening()
    ctx.daylight_windows = ctx.daylight_windows[:1]
    for slot in ctx.slots:
        if slot.valid_at < NOW + timedelta(minutes=45):
            slot.import_price = 0.01
            slot.baseline_load_forecast_upper_kw = 20
    desired = action(ctx).desired_state
    assert not desired["daylight_lowest_cost"]["selected"]
    assert desired["daylight_lowest_cost"]["reason"] == "ev_daylight_candidate_not_selected"
    assert not desired["charging_required_now"]


@pytest.mark.parametrize("mode", ["split", "adaptive"])
def test_combined_daylight_explanation_does_not_claim_cost_neutrality_after_learned_rate_validation(mode):
    ctx = evening()
    ctx.daylight_windows = ctx.daylight_windows[:1]
    ctx.ev_evidence["performance"] = {"aggregate": {"minutes": 60, "soc_per_kwh": 0.6}}
    for slot in ctx.slots[3:-6]:
        slot.baseline_load_forecast_upper_kw = 20
    planned = action(ctx, mode, ev_earliest_start="23:00")
    desired = planned.desired_state
    daylight = desired["daylight_lowest_cost"]
    assert not desired["infeasible"]
    assert desired["optimization"]["projected_departure_soc"] == 80
    assert daylight["reason"] == "ev_daylight_lowest_cost_with_ready_by_fallback"
    assert {row["allocation_source"] for row in desired["allocated_slots"]} == {"daylight", "ready_by_fallback"}
    assert desired["optimization"]["modelled_incremental_cost"] > daylight["daylight_candidate_cost"]
    assert daylight["daylight_candidate_cost"] > daylight["ready_by_candidate_cost"]
    displayed = plain_action(planned)
    for explanation in (
        displayed["why"],
        displayed["desired_state"]["Daylight lowest-cost charging"]["Status"],
    ):
        assert "without increasing" not in explanation
        assert "capacity, readiness and estimated cost" in explanation


@pytest.mark.parametrize("effective_price", [None, 0])
def test_legacy_daylight_cost_comparison_preserves_missing_and_zero_effective_price(effective_price):
    ctx = evening()
    ctx.current_ev_soc_percent = 79
    standard = EVChargeSchedule([
        EVChargeAllocation(ctx.slots[-2].valid_at, 1, 1, 0.1, effective_price=effective_price,
                           interval_end=ctx.slots[-1].valid_at, physical_power_kw=7),
    ], 80, 80, 1, False, "ready_by")
    selected, evidence = _daylight_preferred_ev_schedule(
        ctx, standard_schedule=standard, enabled=True, current_soc_percent=79,
        target_soc_percent=80, ready_by=READY, earliest_start=NOW, charge_rate_kw=7,
        soc_per_kwh=1.1825, interval_minutes=15, carbon_weight=0,
        continuous=False, continue_current=False, force_current=False, max_import_price=None,
    )
    assert selected is not standard
    assert evidence["selected"]
    assert evidence["ready_by_candidate_cost"] == pytest.approx((0.1 if effective_price is None else 0) / 1.1825,
                                                                abs=0.00005)
