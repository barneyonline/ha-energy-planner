"""Exercise AI schedule admission when local device evidence is incomplete or retained."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from ai_schedule_test_helpers import mixed_site_snapshot

from custom_components.ha_energy_planner.ai_ownership import control_signature
from custom_components.ha_energy_planner.ai_projection import _comfort_outcome, _ev_action, permitted_targets, project
from custom_components.ha_energy_planner.ai_schedule import Schedule, ScheduleError, decode_schedule
from custom_components.ha_energy_planner.climate_models import ClimateTrajectory
from custom_components.ha_energy_planner.const import (
    AI_CONTINUATION,
    CONF_BATTERY_USABLE_CAPACITY_KWH,
    CONF_EV_CHARGE_RATE_KW,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
)
from custom_components.ha_energy_planner.models import ActionAsset, ActionKind, OccupancyState
from custom_components.ha_energy_planner.ownership import OwnershipState
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.planner_hvac import HVAC_PRECONDITION_PROJECTED_LOAD_KW

_NOW = datetime(2026, 12, 11, tzinfo=UTC)
_NO_ACTION = Schedule((), "no_opportunity")


@pytest.fixture
def site():
    return mixed_site_snapshot(_NOW)


def _schedule(site, operation: str) -> Schedule:
    context, options, response, end = site
    actions = [action for action in response["actions"] if action["operation"] == operation]
    return decode_schedule(
        {"data": {**response, "actions": actions}},
        targets=permitted_targets(context, options), start=_NOW, end=end,
    )


def test_ai_ev_rejects_missing_forecast_tail(site) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "charge_ev")
    context.slots = [slot for slot in context.slots if slot.valid_at < schedule.actions[0].end - timedelta(minutes=5)]

    with pytest.raises(ScheduleError, match="^ai_action_forecast_gap$"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_ev_compilation_checks_the_charging_rate_at_its_boundary(site) -> None:
    context, options, _, _ = site
    (intent,) = _schedule(site, "charge_ev").actions
    options[CONF_EV_CHARGE_RATE_KW] = 0
    assert "charge_ev" not in permitted_targets(context, options)
    first_slot = context.slots[5]

    with pytest.raises(ScheduleError, match="^ai_ev_power_unavailable$"):
        _ev_action(context, DryRunPlanner(options), intent, intent.end,
                   [(first_slot, intent.start, intent.end)], context.current_ev_soc_percent, 0)


@pytest.mark.parametrize("cause", ["dwell", "target"])
def test_second_ev_window_cannot_bypass_dwell_or_charge_an_already_ready_vehicle(site, cause) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "charge_ev")
    (first,) = schedule.actions
    start = first.end
    if cause == "target":
        context.ev_target_soc_percent = context.current_ev_soc_percent + 1
        start += timedelta(minutes=15)
    schedule = replace(schedule, actions=(first, replace(first, start=start, end=start + timedelta(minutes=25))))

    expected = "ai_action_dwell" if cause == "dwell" else "ai_ev_target_reached_or_invalid"
    with pytest.raises(ScheduleError, match=f"^{expected}$"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


@pytest.mark.parametrize("budget", [2, 3])
def test_ai_ev_windows_share_the_emergency_price_budget(site, budget) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "charge_ev")
    (first,) = schedule.actions
    second = replace(first, start=first.end + timedelta(minutes=15), end=first.end + timedelta(minutes=40))
    schedule = replace(schedule, actions=(first, second))
    options.update({
        CONF_EV_PRICE_LIMIT_ENABLED: True, CONF_EV_MAX_IMPORT_PRICE: 0.40,
        "ev_price_policy": "departure_priority", "ev_emergency_price": 0.75, "ev_emergency_budget": budget,
    })
    for slot in context.slots:
        slot.import_price = 0.60

    planner = DryRunPlanner(options)
    if budget == 2:
        first_plan, _ = project(planner, context, replace(schedule, actions=(first,)), status="ai_accepted")
        assert len(first_plan.actions) == 1
        with pytest.raises(ScheduleError, match="^ai_ev_price_limit$"):
            project(planner, context, schedule, status="ai_accepted")
    else:
        plan, _ = project(planner, context, schedule, status="ai_accepted")
        assert [action.execute_not_before for action in plan.actions] == [first.start, second.start]
        assert all(action.desired_state["price_limit"] == 0.40 for action in plan.actions)


@pytest.mark.parametrize("missing", ["recovery_forecast", "validated_model"])
def test_ai_climate_requires_recovery_coverage_and_a_validated_trajectory(site, missing) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "heat")
    if missing == "recovery_forecast":
        context.slots = [slot for slot in context.slots if slot.valid_at < schedule.actions[0].end]
        expected = "ai_hvac_recovery_coverage"
    else:
        context.climate_engine = {}
        expected = "ai_hvac_trajectory_unproven"

    with pytest.raises(ScheduleError, match=f"^{expected}$"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_ai_comfort_distinguishes_absent_targets_from_an_unoccupied_trajectory(site) -> None:
    context, _, _, _ = site
    context.slots = context.slots[:2]
    context.occupancy_state = OccupancyState.AWAY
    assert _comfort_outcome(context, None) is None
    path = ClimateTrajectory((18, 25), (1, 1))
    assert _comfort_outcome(replace(context, occupied_temperature_low_c=None), path) is None
    assert _comfort_outcome(context, path) == {"min_temperature_c": 18, "max_temperature_c": 25}


@pytest.mark.parametrize("live_kw", [0.5, 2.5])
def test_ai_no_action_carries_the_larger_of_measured_and_fallback_climate_load(site, live_kw) -> None:
    context, options, _, _ = site
    context.climate_engine = {}
    context.current_hvac_power_kw = live_kw

    plan, projected = project(DryRunPlanner(options), context, _NO_ACTION, status="ai_accepted")

    assert not plan.actions
    assert plan.device_plans["climate"]["ai_comfort"]["proposed"] is None
    expected = max(live_kw, HVAC_PRECONDITION_PROJECTED_LOAD_KW)
    assert {slot.projected_hvac_load_kw for slot in projected.slots} == {expected}
    assert not any(slot.projected_hvac_load_kw for slot in context.slots)


def test_missing_battery_capacity_blocks_takeover_but_preserves_an_empty_schedule(site) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "battery_profile")
    options[CONF_BATTERY_USABLE_CAPACITY_KWH] = 0
    planner = DryRunPlanner(options)

    with pytest.raises(ScheduleError, match="^ai_battery_takeover_unproven$"):
        project(planner, context, schedule, status="ai_accepted")
    plan, projected = project(planner, context, _NO_ACTION, status="ai_accepted")
    assert plan.estimated_daily_cost is None
    assert not plan.actions
    assert all(slot.projected_battery_soc_percent is None for slot in projected.slots)


def test_battery_reprojection_ignores_elapsed_forecast_slots(site) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "battery_profile")
    context.created_at += timedelta(minutes=10)

    plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")

    assert plan.actions[0].kind == ActionKind.SET_PROFILE
    assert all(slot.projected_battery_soc_percent is None for slot in projected.slots[:2])
    assert projected.slots[2].projected_battery_soc_percent == context.current_battery_soc_percent


def test_expired_ev_end_never_credits_unconfirmed_household_capacity(site) -> None:
    context, options, _, _ = site
    context.ev_evidence["ai_reserved_ev_kw"] = options[CONF_EV_CHARGE_RATE_KW]
    context.ev_charging = True

    plan, projected = project(
        DryRunPlanner(options), context, _NO_ACTION, status="ai_accepted", active_ends={"vehicle": context.created_at},
    )

    assert not plan.actions
    assert {slot.projected_ev_load_kw for slot in projected.slots} == {options[CONF_EV_CHARGE_RATE_KW]}


@pytest.mark.parametrize("watts", [None, 0])
def test_owned_settings_remain_in_projection_until_their_local_end(site, watts) -> None:
    context, options, _, _ = site
    context.export_limit["feedback"]["watts"] = watts
    restore_at = _NOW + timedelta(minutes=17)
    baseline = context.enphase_full_backup_profile
    context.current_enphase_profile = context.enphase_self_consumption_profile

    _, projected = project(
        DryRunPlanner(options), context, _NO_ACTION, status="ai_accepted",
        active_ends={"battery": restore_at, "export": restore_at}, ownership=OwnershipState(enphase_profile=baseline),
    )

    before = [slot for slot in projected.slots if slot.valid_at < restore_at]
    after = [slot for slot in projected.slots if slot.valid_at >= restore_at]
    assert {slot.confirmed_export_cap_kw for slot in before} == {None if watts is None else 0.0}
    assert {slot.confirmed_export_cap_kw for slot in after} == {None}
    assert {slot.planned_battery_profile for slot in before} == {None}
    assert {slot.planned_battery_profile for slot in after} == {baseline}


@pytest.mark.parametrize("matching_tariff_still_present", [False, True])
def test_owned_export_preview_is_kept_only_for_matching_tariff_evidence(site, matching_tariff_still_present) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "export_limit")
    (intent,) = schedule.actions
    (matching_block,) = context.export_limit["blocks"]
    unrelated_block = {
        **matching_block, "start": (intent.start - timedelta(minutes=30)).isoformat(),
        "end": (intent.start - timedelta(minutes=5)).isoformat(),
    }
    context.export_limit["blocks"] = [unrelated_block]
    if matching_tariff_still_present:
        context.export_limit["blocks"].append(matching_block)

    plan, projected = project(
        DryRunPlanner(options), context, schedule, status="ai_accepted", active_ends={"export": intent.end},
    )

    assert not plan.actions
    assert len(projected.export_limit["scheduled_blocks"]) == int(matching_tariff_still_present)
    if matching_tariff_still_present:
        assert projected.export_limit["scheduled_blocks"][0]["end"] == intent.end.isoformat()


def test_battery_hold_applies_to_acquisition_but_not_identical_continuation(site) -> None:
    context, options, _, _ = site
    schedule = _schedule(site, "battery_profile")
    (intent,) = schedule.actions
    planner = DryRunPlanner(options)
    plan, _ = project(planner, context, schedule, status="ai_accepted")
    owned_until = intent.end - timedelta(minutes=5)
    ownership = OwnershipState(
        enphase_profile=context.enphase_full_backup_profile, enphase_profile_changed_at=intent.start,
    )
    with pytest.raises(ScheduleError, match="^enphase_profile_hold_active$"):
        project(planner, context, schedule, status="ai_accepted", ownership=ownership)

    context.current_enphase_profile = context.enphase_self_consumption_profile
    result, _ = project(
        planner, context, schedule, status="ai_accepted", ownership=ownership, new_response=True,
        active_ends={"battery": owned_until},
        active_windows={"battery": {"end": owned_until.isoformat(), "intent": control_signature(plan.actions[0])}},
    )
    assert result.actions[0].desired_state[AI_CONTINUATION] == owned_until.isoformat()


def test_ai_plans_omit_readiness_when_its_area_is_absent(site) -> None:
    context, options, _, _ = site
    options[CONF_EV_CONTROL_ENABLED] = False
    context.export_limit = {}
    planner = DryRunPlanner(options)

    accepted, _ = project(planner, context, _NO_ACTION, status="ai_accepted")
    unavailable, _ = project(planner, context, None, status="ai_provider_unavailable")

    assert "ai_readiness" not in accepted.device_plans["ev"]
    assert ActionAsset.ENPHASE_EXPORT_LIMIT not in unavailable.control_area_health
