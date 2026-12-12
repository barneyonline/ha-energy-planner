"""Exercise the AI Task contract, joint admission and local runtime fences."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from ai_schedule_test_helpers import mixed_site_snapshot, request_snapshot
from homeassistant.components.ai_task import AITaskEntityFeature, GenDataTaskResult, services
from homeassistant.components.ai_task.const import DATA_COMPONENT, DATA_PREFERENCES
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from test_export_limit import DATA as EXPORT_DATA
from test_export_limit import OPTIONS as EXPORT_OPTIONS
from test_export_limit import action as export_action
from test_export_limit import setup as export_setup  # noqa: F401 - pytest fixture

from custom_components.ha_energy_planner import ai_projection, ai_runtime
from custom_components.ha_energy_planner.ai_ownership import (
    acquisition_rejection,
    active_ends,
    async_continue_end,
    async_finish_ends,
    async_reserve_end,
    async_schedule_inherited_release,
    control_signature,
)
from custom_components.ha_energy_planner.ai_projection import permitted_targets, project
from custom_components.ha_energy_planner.ai_schedule import (
    Schedule,
    ScheduleError,
    async_request_schedule,
    decode_schedule,
    ev_power_kw,
    instructions,
)
from custom_components.ha_energy_planner.calendar import _ev_charging_events
from custom_components.ha_energy_planner.climate_models import ClimateSetting, ClimateTrajectory
from custom_components.ha_energy_planner.const import (
    AI_CONTINUATION,
    AI_END,
    AI_WINDOW,
    CONF_AI_PLANNING_PROVIDER,
    CONF_AI_PLANNING_REFRESH_INTERVAL,
    CONF_AI_TIMEOUT_SECONDS,
    CONF_AMBER_EXPORT_PRICE,
    CONF_AMBER_IMPORT_PRICE,
    CONF_BATTERY_SOC,
    CONF_CLIMATE_CONTROL_ENABLED,
    CONF_DECISION_SOURCE,
    CONF_DRY_RUN,
    CONF_ENPHASE_AI_PROFILE,
    CONF_ENPHASE_CONTROL_ENABLED,
    CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED,
    CONF_ENPHASE_PROFILE,
    CONF_ENPHASE_SELF_CONSUMPTION_PROFILE,
    CONF_EV_CONTROL_ENABLED,
    CONF_EV_MAX_IMPORT_PRICE,
    CONF_EV_PRICE_LIMIT_ENABLED,
    CONF_GRID_EXPORT_LIMIT_KW,
    CONF_GRID_IMPORT_LIMIT_KW,
    CONF_HOUSEHOLD_LOAD,
    CONF_PLANNER_ENABLED,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PV_FORECAST,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.coordinator import (
    EnergyPlannerCoordinator,
    _decision_input_fingerprint,
    _PlanExecution,
)
from custom_components.ha_energy_planner.executor import Executor, _inside_execution_window
from custom_components.ha_energy_planner.inputs import InputManager, _TariffInput
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    DecisionContext,
    DecisionSlot,
    InputHealth,
    OccupancyState,
    OutcomeResult,
    Override,
    PlanAction,
    PlannerMode,
)
from custom_components.ha_energy_planner.planner import DryRunPlanner
from custom_components.ha_energy_planner.preflight import _current_plan_report, production_evidence_fingerprint
from custom_components.ha_energy_planner.startup_recovery import _async_run_startup_auto_recovery_validation
from custom_components.ha_energy_planner.storage import _PENDING_EV_RELEASE_RECOVERY, PlannerStore

_NOW = datetime(2026, 12, 11, tzinfo=UTC)
_TARGETS = {"charge_ev": "vehicle"}
_OPTIONS = {
    **DEFAULT_OPTIONS, CONF_PLANNER_ENABLED: True, CONF_DRY_RUN: True, CONF_EV_CONTROL_ENABLED: True,
    CONF_AI_PLANNING_PROVIDER: "ai_task.test",
}


def _context() -> DecisionContext:
    return DecisionContext(
        created_at=_NOW, plan_id="local-plan-id", current_battery_soc_percent=60,
        current_ev_soc_percent=40, occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY, ev_connected=True, ev_charging=False,
        ev_target_soc_percent=80, ev_ready_by="07:00", ev_vehicle_id="private-vehicle-id",
        slots=[DecisionSlot(_NOW + i * timedelta(minutes=5), 0.15, 0.05, 0.2, 1.1) for i in range(12)],
    )


def _action() -> dict[str, str]:
    return {
        "operation": "charge_ev", "target": "vehicle",
        "start": (_NOW + timedelta(minutes=5)).isoformat(),
        "end": (_NOW + timedelta(minutes=35)).isoformat(),
    }


def _reply(*rows: dict[str, object]) -> dict[str, object]:
    return {"data": {
        "version": 1, "outcome": "schedule" if rows else "no_action",
        "rationale": "ready_by" if rows else "no_opportunity", "actions": list(rows),
    }}


def _decode(response: dict[str, object]) -> Schedule:
    return decode_schedule(response, targets=_TARGETS, start=_NOW, end=_NOW + timedelta(hours=1))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"start": "2026-12-11T00:05"}, "ai_invalid_time"),
        ({"start": "2026-12-99T00:05:00+00:00"}, "ai_invalid_time"),
        ({"start": 43200}, "ai_invalid_time"),
        ({"end": (_NOW + timedelta(hours=2)).isoformat()}, "ai_action_outside_horizon"),
        ({"target": "switch.private_charger"}, "ai_unsupported_target"),
        ({"operation": "service"}, "ai_unsupported_target"),
        ({"setting": "on"}, "ai_invalid_setting"),
        ({"safety_stop": True}, "ai_invalid_action"),
    ],
)
def test_invalid_action_rejects_entire_response(change, reason) -> None:
    with pytest.raises(ScheduleError, match=reason):
        _decode(_reply({**_action(), **change}))


def test_overlap_and_explicit_no_action() -> None:
    first = _action()
    second = {**first, "start": (_NOW + timedelta(minutes=15)).isoformat()}
    with pytest.raises(ScheduleError, match="ai_overlapping_actions"):
        _decode(_reply(first, second))
    assert _decode(_reply()).actions == ()


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({}, "ai_invalid_response"),
        ({"data": []}, "ai_invalid_response"),
        ({"data": {"actions": []}}, "ai_invalid_response"),
        ({"data": {**_reply()["data"], "version": True}}, "ai_invalid_version"),
        ({"data": {**_reply()["data"], "version": 2}}, "ai_invalid_version"),
        ({"data": {**_reply()["data"], "rationale": "free text"}}, "ai_invalid_rationale"),
        ({"data": {**_reply()["data"], "rationale": []}}, "ai_invalid_rationale"),
        ({"data": {**_reply()["data"], "actions": [_action()] * 33}}, "ai_invalid_action_count"),
        ({"data": {**_reply()["data"], "actions": "[]"}}, "ai_invalid_action_count"),
        ({"data": {**_reply()["data"], "outcome": "schedule"}}, "ai_invalid_outcome"),
        ({"data": {**_reply()["data"], "outcome": "schedule", "actions": [False]}}, "ai_invalid_action"),
    ],
)
def test_response_envelope_is_enforced_before_interpreting_actions(response, reason) -> None:
    with pytest.raises(ScheduleError, match=reason):
        _decode(response)


@pytest.mark.parametrize("temperature", [None, True, float("nan"), float("inf"), 41, "22"])
def test_climate_target_must_be_a_finite_number_in_range(temperature) -> None:
    with pytest.raises(ScheduleError, match="ai_invalid_temperature"):
        decode_schedule(_reply({
            **_action(), "operation": "cool", "target": "climate", "temperature_c": temperature,
        }), targets={"cool": "climate"}, start=_NOW, end=_NOW + timedelta(hours=1))


def test_request_shares_only_allowlisted_evidence() -> None:
    context = _context()
    context.ev_evidence["unrelated"] = "private sensor history"
    payload = instructions(context, _OPTIONS, _TARGETS)
    assert "private" not in payload
    assert "ai_task.test" not in payload
    captured = request_snapshot(payload)
    assert captured["ev"]["soc_percent"] == 40
    assert "net electricity cost" in payload
    assert captured["forecast_quality"]["overall_confidence"] == context.forecast_confidence
    assert captured["ev"]["ready_by"] == "2026-12-11T07:00:00+00:00"
    assert "climate" not in captured
    assert len(captured["forecast"]) == len(context.slots)


def test_climate_and_export_request_share_only_bounded_aggregate_values(monkeypatch) -> None:
    context = _context()
    context.climate_inputs = {
        "zones": {"switch.private_room": {"temperature_entity": "sensor.private", "temperature": 23}}
    }
    context.export_limit = {"blocks": [{"start": _NOW.isoformat(), "end": _action()["end"], "watts": 0}]}
    payload = instructions(context, _OPTIONS, {"cool": "climate", "export_limit": "export"})
    captured = request_snapshot(payload)
    assert "private" not in payload
    assert captured["climate"]["zone_temperatures_c"] == [23]
    assert captured["export_intervals"][0][-1] == "zero"
    monkeypatch.setattr("custom_components.ha_energy_planner.ai_schedule.MAX_REQUEST_BYTES", 1)
    with pytest.raises(ScheduleError, match="ai_request_too_large"):
        instructions(context, _OPTIONS, _TARGETS)


@pytest.mark.parametrize("no_action", [False, True])
def test_core_ai_task_schedule_round_trip(tmp_path, no_action) -> None:
    """Use Core's AI Task helper without putting the raw prompt on the event bus."""
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        hass.states.async_set("ai_task.test", "ready")
        response = _reply() if no_action else _reply(_action(), {
            **_action(), "start": (_NOW + timedelta(minutes=40)).isoformat(),
            "end": (_NOW + timedelta(minutes=55)).isoformat(),
        })

        async def request(session, task, context):
            assert task.name == "Energy Planner schedule"
            snapshot = request_snapshot(task.instructions)
            assert ("climate" in snapshot) == no_action
            assert snapshot["live_kw"]["grid"] is None
            assert snapshot["continuity"]["previous_windows"] == []
            assert task.structure(response["data"]) == response["data"]
            assert task.llm_api is None
            return GenDataTaskResult("fake-session", response["data"])

        provider = SimpleNamespace(
            supported_features=AITaskEntityFeature.GENERATE_DATA, internal_async_generate_data=request,
        )
        hass.data[DATA_COMPONENT] = SimpleNamespace(
            get_entity=lambda name: provider if name == "ai_task.test" else None,
        )
        hass.data[DATA_PREFERENCES] = SimpleNamespace(gen_data_entity_id=None)
        services.async_setup_services(hass)
        events = []
        hass.bus.async_listen(EVENT_CALL_SERVICE, lambda event: events.append(event.data))
        result = await async_request_schedule(
            hass, "ai_task.test", _context(), _OPTIONS, {"cool": "climate"} if no_action else _TARGETS,
            _NOW + timedelta(hours=1),
        )
        assert len(result.actions) == (0 if no_action else 2)
        await hass.async_block_till_done()
        assert not events
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("provider_result", ["unavailable", "exception", "timeout", "late"])
def test_ai_task_calls_fail_closed(tmp_path, monkeypatch, provider_result) -> None:
    async def run() -> None:
        from homeassistant.components import ai_task

        hass = HomeAssistant(str(tmp_path))
        hass.states.async_set("ai_task.test", "unavailable" if provider_result == "unavailable" else "ready")
        services.async_setup_services(hass)
        entered = False

        async def request(*args, **kwargs):
            nonlocal entered
            entered = True
            if provider_result == "timeout":
                raise TimeoutError
            if provider_result == "late":
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return GenDataTaskResult("late", _reply()["data"])
            raise RuntimeError("invalid provider reply")

        monkeypatch.setattr(ai_task, "async_generate_data", request)
        options = {**_OPTIONS, CONF_AI_TIMEOUT_SECONDS: 1}
        reason = {"unavailable": "ai_provider_unavailable", "exception": "ai_provider_failed",
                  "timeout": "ai_timeout", "late": "ai_timeout"}
        with pytest.raises(ScheduleError, match=reason[provider_result]):
            await async_request_schedule(hass, "ai_task.test", _context(), options, _TARGETS,
                                         _NOW + timedelta(hours=1))
        assert entered == (provider_result != "unavailable")
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_ai_plan_is_projected_without_invoking_the_optimizer(monkeypatch) -> None:
    context = _context()
    planner = DryRunPlanner(_OPTIONS)
    monkeypatch.setattr(planner, "_actions", lambda *_: pytest.fail("optimizer was called"))
    plan, projected = project(planner, context, _decode(_reply(_action())), status="ai_accepted", revision=3)
    assert plan.decision_audit["ai_revision"] == 3
    assert len(plan.actions) == 1
    assert plan.actions[0].desired_state["infeasible"]
    assert plan.actions[0].desired_state["ai_end_at"] == _action()["end"]
    assert all(slot.projected_ev_load_kw == 0 for slot in context.slots)
    assert any(slot.projected_ev_load_kw > 0 for slot in projected.slots)


def test_ai_dispatch_window_excludes_its_upper_boundary() -> None:
    plan, _ = project(DryRunPlanner(_OPTIONS), _context(), _decode(_reply(_action())), status="ai_accepted")
    action = plan.actions[0]
    deadline = action.execute_not_after
    assert _inside_execution_window(action, deadline - timedelta(microseconds=1))
    assert not _inside_execution_window(action, deadline)
    deterministic = replace(action, desired_state={"charging_required_now": True})
    assert _inside_execution_window(deterministic, deadline - timedelta(microseconds=1))
    assert not _inside_execution_window(deterministic, deadline)


def test_compares_both_sources_on_a_single_forecast_snapshot() -> None:
    context = _context()
    deterministic = DryRunPlanner(_OPTIONS).create_plan(_context())
    ai, projected = project(
        DryRunPlanner(_OPTIONS), context, _decode(_reply()), status="ai_accepted", revision=1,
    )
    assert deterministic.created_at == ai.created_at == context.created_at
    assert deterministic.preview == ai.preview
    assert deterministic.actions
    assert ai.actions == []
    assert ai.device_plans["ev"]["ai_readiness"]["shortfall_percent"] == 40
    assert projected is not context


def test_mixed_site_replay_compares_sources_and_enforces_shared_capacity() -> None:
    context, options, response, end = mixed_site_snapshot(_NOW)
    schedule = decode_schedule({"data": response}, targets=permitted_targets(context, options), start=_NOW, end=end)

    deterministic = DryRunPlanner(options).create_plan(deepcopy(context))
    plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert {action.asset for action in plan.actions} == set(ActionAsset)
    assert plan.estimated_daily_cost is not None and deterministic.estimated_daily_cost is not None
    assert plan.device_plans["climate"]["ai_comfort"]["proposed"]["occupied_shortfall_c"] == 0
    assert 40 < plan.device_plans["ev"]["ai_readiness"]["projected_soc_percent"] < 80
    assert projected.slots[10].projected_battery_kw > 0
    assert plan.device_plans[ActionAsset.ENPHASE_EXPORT_LIMIT]["timeline"][0]["watts"] == 0

    context.current_hvac_power_kw = 0
    without_climate = replace(schedule, actions=tuple(row for row in schedule.actions if row.target != "climate"))
    with pytest.raises(ScheduleError, match="grid_import_limit_exceeded"):
        project(
            DryRunPlanner({**options, CONF_GRID_IMPORT_LIMIT_KW: 8.5}), context, without_climate, status="ai_accepted",
        )

    context.ev_evidence.update(ai_other_ev_kw=0.5, ai_grid_limit_kw=9.0)
    with pytest.raises(ScheduleError, match="grid_import_limit_exceeded"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_a_new_response_with_an_elapsed_execution_window_is_rejected() -> None:
    context = _context()
    context.created_at += timedelta(minutes=10)
    with pytest.raises(ScheduleError, match="ai_execution_window_elapsed"):
        project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted", new_response=True)
    plan, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
    assert not plan.actions


def test_joint_load_exceeding_grid_limit_rejects_plan() -> None:
    context = _context()
    options = {**_OPTIONS, CONF_GRID_IMPORT_LIMIT_KW: 10}
    project(DryRunPlanner(options), context, _decode(_reply(_action())), status="ai_accepted")
    for slot in context.slots:
        slot.projected_hvac_load_kw = 5
    with pytest.raises(ScheduleError, match="grid_import_limit_exceeded"):
        project(DryRunPlanner(options), context, _decode(_reply(_action())), status="ai_accepted")


@pytest.mark.parametrize(
    ("options", "body", "reason"),
    [
        ({}, {"end": (_NOW + timedelta(minutes=10)).isoformat()}, "ai_ev_dwell"),
        ({"ev_earliest_start": "03:00"}, {}, "ai_ev_outside_charging_window"),
        ({CONF_EV_PRICE_LIMIT_ENABLED: True, CONF_EV_MAX_IMPORT_PRICE: 0.1}, {}, "ai_ev_price_limit"),
        ({CONF_EV_CONTROL_ENABLED: False}, {}, "ai_target_no_longer_available"),
    ],
)
def test_ev_schedule_respects_local_time_price_and_control_policy(options, body, reason) -> None:
    proposal = _decode(_reply({**_action(), **body}))
    with pytest.raises(ScheduleError, match=reason):
        project(DryRunPlanner({**_OPTIONS, **options}), _context(), proposal, status="ai_accepted")


def test_missing_forecast_inside_a_proposed_window_rejects_whole_schedule() -> None:
    context = _context()
    context.slots[2].baseline_load_forecast_kw = None
    with pytest.raises(ScheduleError, match="ai_action_forecast_gap"):
        project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
    gap = replace(context, slots=context.slots[:2] + context.slots[3:])
    with pytest.raises(ScheduleError, match="ai_action_forecast_gap"):
        project(DryRunPlanner(_OPTIONS), gap, _decode(_reply(_action())), status="ai_accepted")


def test_calendar_uses_exact_partial_ev_window_and_energy() -> None:
    start, end = (_NOW + timedelta(minutes=offset) for offset in (2, 19))
    schedule = _decode(_reply({**_action(), "start": start.isoformat(), "end": end.isoformat()}))
    plan, _ = project(DryRunPlanner(_OPTIONS), _context(), schedule, status="ai_accepted")
    (event,) = _ev_charging_events(plan.actions[0], plan.interval_minutes)
    assert (event.start, event.end) == (start, end)
    allocations = plan.actions[0].desired_state["allocated_slots"]
    assert sum(row["energy_kwh"] for row in allocations) == pytest.approx(17 / 60 * _OPTIONS["ev_charge_rate_kw"])


def test_no_action_keeps_owned_ev_energy_through_its_end_only() -> None:
    context = _context()
    context.ev_charging = True
    context.ev_evidence["ai_reserved_ev_kw"] = 7.0
    end = _NOW + timedelta(minutes=17)
    plan, projected = project(
        DryRunPlanner(_OPTIONS), context, _decode(_reply()), status="ai_accepted", active_ends={"vehicle": end},
    )
    assert not plan.actions
    assert plan.device_plans["ev"]["ai_readiness"]["projected_soc_percent"] == pytest.approx(43.967)
    assert any(slot.end_at == end and slot.projected_ev_load_kw == 7 for slot in projected.slots)
    assert all(slot.projected_ev_load_kw == 0 for slot in projected.slots if slot.valid_at >= end)


def test_material_identity_survives_clock_tick_and_explain_activity() -> None:
    states = {
        "sensor.power": SimpleNamespace(state="1.00"),
        "sensor.soc": SimpleNamespace(state="45"),
        "ai_task.explain": SimpleNamespace(state="1"),
    }
    hass = SimpleNamespace(states=states)
    entry_data = {
        "ev_power_entity": "sensor.power", "ev_soc_entity": "sensor.soc",
        "ai_task_entity": "ai_task.explain",
    }
    first = _decision_input_fingerprint(hass, entry_data, _OPTIONS, [], now=_NOW, include_time_bucket=False)
    states["sensor.power"].state = "1.1"
    states["ai_task.explain"].state = "2"
    later = _NOW + timedelta(minutes=5)
    assert _decision_input_fingerprint(hass, entry_data, _OPTIONS, [], now=later, include_time_bucket=False) == first
    states["sensor.soc"].state = "50"
    assert _decision_input_fingerprint(hass, entry_data, _OPTIONS, [], now=later, include_time_bucket=False) != first
    states["sensor.power"].state = "unavailable"
    states["sensor.soc"].state = "45"
    assert _decision_input_fingerprint(hass, entry_data, _OPTIONS, [], now=later, include_time_bucket=False) != first


def test_unchanged_tariff_reporting_time_keeps_ai_material_identity() -> None:
    tariff = SimpleNamespace(state="0.2", attributes={"unit_of_measurement": "AUD/kWh"}, last_updated=_NOW)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: tariff))
    mapping = {CONF_AMBER_IMPORT_PRICE: "sensor.tariff"}
    later = _NOW + timedelta(minutes=1)
    fingerprint = _decision_input_fingerprint(hass, mapping, _OPTIONS, [], now=later, include_time_bucket=False)
    tariff.last_updated = later
    assert _decision_input_fingerprint(hass, mapping, _OPTIONS, [], now=later, include_time_bucket=False) == fingerprint
    tariff.state = "0.3"
    assert _decision_input_fingerprint(hass, mapping, _OPTIONS, [], now=later, include_time_bucket=False) != fingerprint


def test_battery_telemetry_below_material_threshold_preserves_request_identity() -> None:
    battery = SimpleNamespace(state="50.00", attributes={})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: battery))
    values = {}

    def fingerprint():
        return _decision_input_fingerprint(
            hass, {CONF_BATTERY_SOC: "sensor.battery"}, _OPTIONS, [], now=_NOW,
            include_time_bucket=False, ai_material_values=values,
        )

    original = fingerprint()
    battery.state = "50.01"
    assert fingerprint() == original
    battery.state = "47.00"
    assert fingerprint() != original
    battery.state = "unavailable"
    assert fingerprint() != original
    assert not values


def test_new_response_cannot_skip_validation_of_an_existing_end() -> None:
    context = _context()
    schedule = _decode(_reply(_action()))
    owned = {"vehicle": schedule.actions[0].end}
    planner = DryRunPlanner(_OPTIONS)
    plan, _ = project(planner, context, schedule, status="ai_accepted", active_ends=owned)
    assert not plan.actions
    with pytest.raises(ScheduleError, match="ai_control_window_reserved"):
        project(planner, context, schedule, status="ai_response_ready", active_ends=owned, new_response=True)


def test_replacement_compiles_a_continuation_only_for_identical_settings() -> None:
    context = _context()
    planner = DryRunPlanner(_OPTIONS)
    incumbent = _decode(_reply(_action()))
    plan, _ = project(planner, context, incumbent, status="ai_accepted")
    prior = incumbent.actions[0].end
    windows = {"vehicle": {"end": prior.isoformat(), "intent": control_signature(plan.actions[0])}}
    renewed = replace(incumbent, actions=(replace(incumbent.actions[0], end=prior + timedelta(minutes=15)),))
    context.ev_charging = True
    context.ev_evidence["ai_reserved_ev_kw"] = 7.0
    updated, _ = project(
        planner, context, renewed, status="ai_response_ready", active_ends={"vehicle": prior},
        active_windows=windows, new_response=True,
    )
    assert updated.actions[0].desired_state[AI_CONTINUATION] == prior.isoformat()
    assert updated.device_plans["ev"]["ai_readiness"]["projected_soc_percent"] == pytest.approx(51.667)
    context.ev_session_generation = 2
    with pytest.raises(ScheduleError, match="ai_control_window_reserved"):
        project(
            planner, context, renewed, status="ai_response_ready", active_ends={"vehicle": prior},
            active_windows=windows, new_response=True,
        )


@pytest.mark.parametrize("fallback", [{"fallback_applied": True}, {"recovery_pending": True}])
def test_ai_ev_waits_for_usable_load_evidence(fallback) -> None:
    context = _context()
    context.input_health = InputHealth.DEGRADED
    context.ev_evidence["load_fallback"] = fallback
    assert permitted_targets(context, _OPTIONS) == {}


def test_export_only_writes_are_bound_to_proposed_tariff_window() -> None:
    context = _context()
    context.input_health = InputHealth.UNSAFE
    context.export_limit = {
        "ready": True, "feedback_ready": True, "feedback": {"watts": None},
        "blocks": [{
            "start": _NOW.isoformat(), "end": (_NOW + timedelta(minutes=30)).isoformat(),
            "watts": 0, "price": -0.1, "confidence": 1,
        }],
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True}
    start = (_NOW + timedelta(minutes=5)).isoformat()
    row = {"operation": "export_limit", "target": "export", "setting": "zero",
           "start": start, "end": (_NOW + timedelta(minutes=20)).isoformat()}
    schedule = decode_schedule(_reply(row), targets={"export_limit": "export"},
                               start=_NOW, end=_NOW + timedelta(hours=1))
    plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert plan.actions[0].kind == ActionKind.SET_EXPORT_LIMIT
    assert plan.actions[0].desired_state["tariff_block"]["start"] == _NOW.isoformat()
    assert projected.export_limit["scheduled_blocks"][0]["start"] == start
    assert plan.preview[0]["assumed_zero_export"] is False
    assert plan.preview[1]["assumed_zero_export"] is True
    unavailable, _ = project(DryRunPlanner(options), context, None, status="ai_timeout")
    assert not unavailable.actions
    assert unavailable.control_area_health[ActionAsset.ENPHASE_EXPORT_LIMIT]["ready"] is False

    with pytest.raises(ScheduleError, match="ai_export_tariff_mismatch"):
        project(DryRunPlanner(options), context, replace(
            schedule, actions=(replace(schedule.actions[0], setting="disabled"),),
        ), status="ai_accepted")
    with pytest.raises(ScheduleError, match="ai_export_cooldown"):
        project(DryRunPlanner(options), context, replace(
            schedule, actions=(replace(schedule.actions[0], end=_NOW + timedelta(minutes=8)),),
        ), status="ai_accepted")
    action = plan.actions[0]
    assert acquisition_rejection(action, action.execute_not_before, options) is None
    assert acquisition_rejection(action, action.execute_not_before + timedelta(seconds=1), options) == "ai_action_dwell"
    with pytest.raises(ScheduleError, match="ai_export_cooldown"):
        project(DryRunPlanner({**options, "command_rate_limit_seconds": 1200}), context, schedule, status="ai_accepted")


def test_export_only_cap_removal_requires_safe_unrestricted_export() -> None:
    context = _context()
    context.input_health = InputHealth.UNSAFE
    context.export_limit = {
        "ready": True, "feedback_ready": True, "feedback": {"watts": 0},
        "blocks": [{"start": _NOW.isoformat(), "end": (_NOW + timedelta(minutes=30)).isoformat(),
                    "watts": None, "price": 0.1, "confidence": 1}],
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True, CONF_GRID_EXPORT_LIMIT_KW: 2}
    row = {"operation": "export_limit", "target": "export", "setting": "disabled",
           "start": (_NOW + timedelta(minutes=5)).isoformat(), "end": (_NOW + timedelta(minutes=25)).isoformat()}
    schedule = decode_schedule(_reply(row), targets={"export_limit": "export"},
                               start=_NOW, end=_NOW + timedelta(hours=1))
    assert project(DryRunPlanner(options), context, schedule, status="ai_accepted")[0].actions
    context.slots[1].pv_forecast_kw = 6
    with pytest.raises(ScheduleError, match="grid_export_limit_exceeded"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_export_projection_restores_the_saved_baseline_at_the_owned_end() -> None:
    context = _context()
    context.export_limit = {
        "feedback_ready": True, "feedback": {"watts": 0},
        "ownership": {"baseline": {"watts": None}},
    }
    end = _NOW + timedelta(minutes=5)
    plan, _ = project(
        DryRunPlanner(_OPTIONS), context, _decode(_reply()), status="ai_accepted", active_ends={"export": end},
    )
    assert plan.preview[0]["assumed_zero_export"] is True
    assert plan.preview[1]["assumed_zero_export"] is False


def test_existing_battery_behavior_is_included_without_a_profile_action() -> None:
    context = _context()
    context.current_enphase_profile = context.enphase_self_consumption_profile = "Self Consumption"
    plan, projected = project(DryRunPlanner(_OPTIONS), context, _decode(_reply()), status="ai_accepted")
    assert not plan.actions
    assert projected.slots[0].projected_battery_kw == pytest.approx(-0.9)
    assert projected.slots[0].projected_battery_soc_percent < context.current_battery_soc_percent
    assert plan.estimated_daily_cost == pytest.approx(0)
    context.current_enphase_profile = "Vendor profile"
    unknown, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply()), status="ai_accepted")
    assert unknown.estimated_daily_cost is None


def test_vendor_managed_battery_does_not_hide_priced_coverage_for_ev_preflight() -> None:
    context = _context()
    context.current_enphase_profile = "Vendor profile"
    context.slots = [DecisionSlot(_NOW + timedelta(minutes=i), 0.15, 0.05, 0.2, 1.1) for i in range(0, 480, 5)]
    plan, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
    assert plan.actions[0].asset == ActionAsset.EV
    assert plan.estimated_daily_cost is None
    report = _current_plan_report(plan, now=_NOW, last_refresh_metadata={"succeeded": True, "completed_at": _NOW})
    assert report["usable_optimization_horizon_hours"] == 8
    assert report["safe"]


def test_enphase_profile_requires_local_savings_in_proposed_interval(monkeypatch) -> None:
    from custom_components.ha_energy_planner import planner as planner_module

    context = _context()
    context.current_enphase_profile = "vendor optimisation"
    context.enphase_ai_profile = context.current_enphase_profile
    context.enphase_arbitrage_profile = "local backup"
    options = {**_OPTIONS, CONF_ENPHASE_CONTROL_ENABLED: True}
    schedule = decode_schedule(_reply({
        "operation": "battery_profile", "target": "battery", "setting": "arbitrage",
        "start": _action()["start"], "end": _action()["end"],
    }), targets={"battery_profile": "battery"}, start=_NOW, end=_NOW + timedelta(hours=1))
    calls = []

    def savings(scoped, *_):
        calls.append((scoped.slots[0].valid_at, scoped.slots[-1].end_at))
        return {"value": 3.0, "source": "test", "direction": "export"}

    monkeypatch.setattr(planner_module, "_arbitrage_value", savings)
    plan, _ = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert plan.actions[0].kind == ActionKind.SET_PROFILE
    assert plan.actions[0].expected_cost_delta == 3.0
    assert (datetime.fromisoformat(_action()["start"]), datetime.fromisoformat(_action()["end"])) in calls


def test_battery_savings_cannot_claim_solar_reserved_for_other_chargers() -> None:
    context = _context()
    context.current_enphase_profile = "Vendor optimisation"
    context.enphase_self_consumption_profile = "Self Consumption"
    for slot in context.slots:
        slot.pv_forecast_kw = 5
        slot.baseline_load_forecast_kw = 1
        slot.export_price = 0.4
    options = {**_OPTIONS, CONF_ENPHASE_CONTROL_ENABLED: True}
    schedule = decode_schedule(_reply({
        "operation": "battery_profile", "target": "battery", "setting": "arbitrage",
        "start": _action()["start"], "end": _action()["end"],
    }), targets={"battery_profile": "battery"}, start=_NOW, end=_NOW + timedelta(hours=1))
    assert project(DryRunPlanner(options), context, schedule, status="ai_accepted")[0].actions
    context.ev_evidence["ai_other_ev_kw"] = 4
    with pytest.raises(ScheduleError, match="ai_battery_takeover_unproven"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_climate_uses_an_independent_trajectory_for_the_selected_window(monkeypatch) -> None:
    context = _context()
    context.current_hvac_mode = "cool"
    context.current_hvac_temperature_c = 23
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 26
    options = {**_OPTIONS, CONF_CLIMATE_CONTROL_ENABLED: True}
    schedule = decode_schedule(_reply({
        "operation": "cool", "target": "climate", "temperature_c": 22,
        "start": _action()["start"], "end": _action()["end"],
    }), targets={"cool": "climate"}, start=_NOW, end=_NOW + timedelta(hours=1))
    calls = []

    def simulate(projected, options, model, intent, *, retained_windows):
        assert {setting.requested_target for setting in intent.values()} == {22}
        calls.append(intent)
        assert not retained_windows
        trajectory = ClimateTrajectory((22.0,) * len(projected.slots), (1.0,) * len(projected.slots))
        return trajectory, trajectory, 0.42

    monkeypatch.setattr(ai_projection, "revalidate_fixed_windows", simulate)
    plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert plan.actions[0].kind == ActionKind.SET_HVAC
    assert set(calls[0].values()) == {ClimateSetting("cool", 22)}
    assert plan.actions[0].expected_cost_delta == 0.42
    assert plan.device_plans["climate"]["ai_comfort"]["proposed"]["occupied_shortfall_c"] == 0
    assert projected.slots[1].projected_hvac_load_kw > 0

    from custom_components.ha_energy_planner import ai_climate, planner_hvac

    with monkeypatch.context() as future:
        main = "switch.main"
        context.climate_inputs = {
            "zone_topology": {"supported": True, "pairs": {main: "climate.main"}, "safe_open_sets": [[main]]},
            "zones": {main: {"temperature": 22, "temperature_entity": "sensor.main", "low": 22, "high": 25,
                             "temperature_source": {"fresh": True}, "cooling_equipment_offset_c": -1}},
        }
        trajectory = ClimateTrajectory((23.0,) * 12, (1.0,) * 12, zones={main: (23.0,) * 12})
        future.setattr(ai_climate, "simulate", lambda *args, **kwargs: trajectory)
        future.setitem(options, "hvac_preconditioning_mode", "cooling_only")
        plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
        assert plan.actions[0].desired_state["zone_power"] == {main: "on"}
        assert plan.actions[0].desired_state["target_temperature"] == 21
        assert projected.climate_inputs["zones"][main]["temperature"] == 22
    context.climate_inputs = {}
    monkeypatch.setattr(planner_hvac, "desired_fields", lambda *_: {"target_temperature": 21})
    project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert set(calls[-1].values()) == {ClimateSetting("cool", 21)}
    for reason in ("zone_control_blocked", "zone_stop"):
        monkeypatch.setattr(planner_hvac, "desired_fields", lambda *_, key=reason: {key: True})
        with pytest.raises(ScheduleError, match="ai_hvac_trajectory_unproven"):
            project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    with pytest.raises(ScheduleError, match="ai_hvac_maximum_lead"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted",
                active_ends={"climate": _NOW + timedelta(minutes=20)},
                active_windows={"climate": {"start": (_NOW - timedelta(minutes=150)).isoformat(),
                                             "intent": {"hvac_mode": "cool", "target_temperature": 22}}})
    with pytest.raises(ScheduleError, match="ai_hvac_maximum_lead"):
        project(DryRunPlanner({**options, "hvac_precondition_max_lead_minutes": 25,
                              "hvac_precondition_lead_minutes": 20}), context, schedule, status="ai_accepted")
    context.hvac_control = {"released_until": (_NOW + timedelta(minutes=10)).isoformat()}
    with pytest.raises(ScheduleError, match="ai_hvac_release_hold"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted",
                active_ends={"climate": _NOW + timedelta(minutes=20)},
                active_windows={"climate": {"start": _NOW.isoformat(),
                                             "intent": {"hvac_mode": "cool", "target_temperature": 22}}})
    context.hvac_control = {}
    context.climate_inputs["zone_topology"] = {"supported": True}
    with pytest.raises(ScheduleError, match="ai_hvac_trajectory_unproven"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    assert len(calls) == 3


def test_provider_change_revokes_plan_authority_without_changing_the_arming_contract(monkeypatch) -> None:
    options = {**_OPTIONS, CONF_DECISION_SOURCE: "ai"}
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator.entry = SimpleNamespace(options=options)
    provider = SimpleNamespace(state="ready")
    coordinator.hass = SimpleNamespace(
        services=SimpleNamespace(has_service=lambda *_: True),
        states=SimpleNamespace(get=lambda _: provider),
    )
    coordinator.ai_planning = ai_runtime.AIPlanningRuntime(None, lambda _: None, lambda: None)
    coordinator.ai_planning.provider = "ai_task.test"
    coordinator.ai_planning.decision = ai_runtime.Decision(5, _decode(_reply()), _NOW + timedelta(minutes=15))
    coordinator.ai_planning.accepted(5)
    monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: _NOW)
    plan, _ = project(DryRunPlanner(options), _context(), _decode(_reply()), status="ai_accepted", revision=5)
    changed = {**options, CONF_AI_PLANNING_PROVIDER: "ai_task.other"}
    assert coordinator._ai_plan_current(plan)
    provider.state = "unavailable"
    assert coordinator._ai_plan_current(plan)
    provider.state = "ready"
    assert production_evidence_fingerprint({}, changed) == production_evidence_fingerprint({}, options)
    coordinator.entry.options = changed
    assert not coordinator._ai_plan_current(plan)
    coordinator.entry.options = {**options, CONF_DECISION_SOURCE: "deterministic"}
    assert not coordinator._ai_plan_current(plan)

    async def rapid_switch() -> None:
        coordinator._options_update_lock = asyncio.Lock()
        coordinator._last_handled_options = options
        coordinator._refresh_generation = 0
        async with coordinator._options_update_lock:
            coordinator.entry.options = changed
            update = asyncio.create_task(coordinator.async_handle_options_update())
            await asyncio.sleep(0)
            coordinator.entry.options = options
            assert not coordinator._ai_plan_current(plan)
            assert coordinator._refresh_generation == 1
            update.cancel()
            await asyncio.gather(update, return_exceptions=True)

    asyncio.run(rapid_switch())


def test_observed_source_switch_invalidates_deterministic_work_before_options_lock() -> None:
    async def run() -> None:
        coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
        coordinator._last_handled_options = _OPTIONS
        coordinator._refresh_generation = 7
        coordinator._options_update_lock = asyncio.Lock()
        coordinator.entry = SimpleNamespace(options={**_OPTIONS, CONF_DECISION_SOURCE: "ai"})
        async with coordinator._options_update_lock:
            update = asyncio.create_task(coordinator.async_handle_options_update())
            await asyncio.sleep(0)
            coordinator.entry.options = _OPTIONS
            assert coordinator._refresh_generation == 8
            update.cancel()
            await asyncio.gather(update, return_exceptions=True)

    asyncio.run(run())


def test_export_retry_uses_published_action_and_rechecks_material_evidence() -> None:
    coordinator = EnergyPlannerCoordinator.__new__(EnergyPlannerCoordinator)
    coordinator._refresh_generation = coordinator._last_decision_generation = 7
    coordinator._ai_plan_current = Mock(return_value=True)
    inputs = Mock(return_value=True)
    coordinator._plan_input_snapshot_matches = inputs
    context = _context()
    plan, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
    block = {"watts": 0}
    action = replace(plan.actions[0], asset=ActionAsset.ENPHASE_EXPORT_LIMIT,
                     desired_state={**plan.actions[0].desired_state, "tariff_block": block})
    plan.actions = [action]
    coordinator._ai_export_admission = _PlanExecution(7, plan, context, _OPTIONS)
    when = action.execute_not_before
    assert coordinator._current_ai_export_action(block, when) is action
    assert coordinator._current_ai_export_action(block, action.execute_not_after) is None
    inputs.return_value = False
    assert coordinator._current_ai_export_action(block, when) is None
    inputs.return_value = True
    coordinator._refresh_generation += 1
    assert coordinator._current_ai_export_action(block, when) is None


def test_fast_startup_result_is_ready_until_its_evidence_expires(monkeypatch) -> None:
    async def run() -> None:
        clock = [_NOW]
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: clock[0])
        monkeypatch.setattr(ai_runtime, "async_request_schedule", AsyncMock(return_value=_decode(_reply())))
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
        end = _NOW + timedelta(hours=1)
        evidence_end = _NOW + timedelta(minutes=2)
        runtime.consider("ready", _context(), _OPTIONS, _TARGETS, end, _NOW, evidence_until=evidence_end)
        await runtime._task
        assert runtime.decision.expires == evidence_end
        assert await runtime.async_wait_for_response()
        clock[0] = evidence_end
        assert not await runtime.async_wait_for_response()

    asyncio.run(run())


def test_ai_evidence_deadline_combines_tariffs_forecasts_and_recovery_by_area() -> None:
    def state(age: int):
        return SimpleNamespace(state="1", last_updated=_NOW - timedelta(minutes=age))

    sensors = {"sensor.import": state(11), "sensor.export": state(10),
               "sensor.pv": state(112), "sensor.load": state(103)}
    issued_at = (_NOW - timedelta(minutes=24)).isoformat()
    manager = InputManager(SimpleNamespace(states=sensors), {
        CONF_AMBER_IMPORT_PRICE: "sensor.import", CONF_AMBER_EXPORT_PRICE: "sensor.export",
        CONF_PV_FORECAST: "sensor.pv", CONF_HOUSEHOLD_LOAD: "sensor.load",
    }, _OPTIONS)
    manager._tariff_inputs = {
        "sensor.import": (sensors["sensor.import"], _TariffInput({})),
        "sensor.export": (sensors["sensor.export"], _TariffInput({"issued_at": issued_at})),
    }
    context = _context()
    assert manager.ai_evidence_deadline(context, {}) is None
    assert manager.ai_evidence_deadline(context, {"export_limit": "export"}) == _NOW + timedelta(minutes=6)
    assert manager.ai_evidence_deadline(context, {"charge_ev": "vehicle"}) == _NOW + timedelta(minutes=8)

    manager.load_forecast_details = {"fallback_applied": True, "fallback_remaining_seconds": 240}
    assert manager.ai_evidence_deadline(context, {"charge_ev": "vehicle"}) == _NOW + timedelta(minutes=4)
    context.weather_evidence["grace_expires_at"] = (_NOW + timedelta(minutes=3)).isoformat()
    assert manager.ai_evidence_deadline(context, {"heat": "climate"}) == _NOW + timedelta(minutes=3)


@pytest.mark.parametrize("label", ["self_consumption", "full_backup", "vendor_control"])
def test_battery_prompt_uses_generic_profile_and_ev_uses_available_capability(label) -> None:
    context = _context()
    context.enphase_self_consumption_profile = "Private self-consumption profile"
    context.enphase_full_backup_profile = "Private backup profile"
    context.current_enphase_profile = {
        "self_consumption": context.enphase_self_consumption_profile,
        "full_backup": context.enphase_full_backup_profile,
        "vendor_control": "Private vendor profile",
    }[label]
    payload = instructions(context, _OPTIONS, {"battery_profile": "battery"})
    assert f'"profile":"{label}"' in payload
    assert context.current_enphase_profile not in payload
    capability = SimpleNamespace(power=Mock(return_value=3.6))
    context.ev_evidence["power_capability"] = capability
    assert ev_power_kw(context, _OPTIONS) == 3.6
    capability.power.assert_called_once()


@pytest.mark.parametrize("export_sample", ["unmapped", "uncaptured", "empty", "unusable"])
def test_incomplete_export_sample_cannot_extend_ai_authority(export_sample) -> None:
    entity = "sensor.export"
    manager = InputManager(SimpleNamespace(states={}), {
        **({CONF_AMBER_EXPORT_PRICE: entity} if export_sample != "unmapped" else {}),
        CONF_AMBER_IMPORT_PRICE: "sensor.import",
    }, _OPTIONS)
    if export_sample in {"empty", "unusable"}:
        state = SimpleNamespace(last_updated=_NOW) if export_sample == "unusable" else None
        manager._tariff_inputs[entity] = (state, _TariffInput({"issued_at": "bad date"}))
    assert manager.ai_evidence_deadline(_context(), {"export_limit": "export"}) is None
    regular_deadline = _NOW + timedelta(minutes=_OPTIONS[CONF_PRICE_FRESHNESS_MINUTES])
    assert manager.ai_evidence_deadline(_context(), {"charge_ev": "vehicle"}) == (
        regular_deadline if export_sample == "unusable" else None
    )


@pytest.mark.parametrize("weather_grace", [None, "bogus", "2026-12-11T00:01:00"])
def test_missing_or_invalid_optional_deadlines_are_ignored(weather_grace) -> None:
    load = SimpleNamespace(state="1250", attributes={"unit": "W"}, last_updated=_NOW - timedelta(days=1))
    manager = InputManager(SimpleNamespace(states={"sensor.load": load}), {
        CONF_HOUSEHOLD_LOAD: "sensor.load",
    }, _OPTIONS)
    manager.load_forecast_details = {"fallback_applied": True}
    context = _context()
    context.weather_evidence["grace_expires_at"] = weather_grace
    assert manager.ai_evidence_deadline(context, {"heat": "climate"}) is None
    assert manager.sampled_household_power_kw() == 1.25
    load.state = "unavailable"
    assert manager.sampled_household_power_kw() is None


def test_ai_runtime_does_not_leave_waiters_when_provider_task_cannot_start(monkeypatch) -> None:
    def reject_spawn(job):
        job.close()
        return None

    async def run():
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: 0)
        unopened = ai_runtime.AIPlanningRuntime(None, reject_spawn, Mock())
        assert unopened.stop() is None
        assert unopened.wake_at(_NOW) is None
        runtime = ai_runtime.AIPlanningRuntime(None, reject_spawn, Mock())
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        assert not runtime.pending
        assert not await runtime.async_wait_for_response()
        assert runtime.wake_at(_NOW) is None
        runtime.accepted(1)
        assert runtime.published is None
        runtime.refresh.assert_not_called()

    asyncio.run(run())


def test_unexpected_provider_failure_retires_authority(monkeypatch) -> None:
    async def run():
        monkeypatch.setattr(ai_runtime, "async_request_schedule", AsyncMock(side_effect=RuntimeError))
        refresh = Mock()
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, refresh)
        runtime.decision = ai_runtime.Decision(1, _decode(_reply()), _NOW + timedelta(minutes=10))
        runtime.accepted(1)
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        assert not await runtime.async_wait_for_response()
        assert runtime.status == "ai_request_failed"
        assert runtime.published is None
        refresh.assert_called_once_with()

    asyncio.run(run())


def test_late_synchronous_provider_response_observes_clock_before_timer_callback(monkeypatch) -> None:
    async def run():
        loop = asyncio.get_running_loop()
        elapsed = loop.time()

        async def response(*_):
            nonlocal elapsed
            elapsed += _OPTIONS[CONF_AI_TIMEOUT_SECONDS]
            return _decode(_reply())

        monkeypatch.setattr(loop, "time", lambda: elapsed)
        monkeypatch.setattr(ai_runtime, "async_request_schedule", response)
        refresh = Mock()
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, refresh)
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        assert not await runtime.async_wait_for_response()
        assert runtime.status == "ai_timeout"
        assert runtime.published is None
        assert refresh.call_count == 2

    asyncio.run(run())


def test_superseded_provider_timeout_does_not_reject_new_evidence(monkeypatch) -> None:
    async def run():
        release = asyncio.Event()
        started = asyncio.Event()

        async def response(*_):
            started.set()
            await release.wait()
            return _decode(_reply())

        loop = asyncio.get_running_loop()
        timers = []
        original_call_at = loop.call_at

        def capture_deadline(when, callback, *args, **kwargs):
            timers.append(callback)
            return original_call_at(when, callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_at", capture_deadline)
        monkeypatch.setattr(ai_runtime, "async_request_schedule", response)
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, Mock())
        end = _NOW + timedelta(hours=1)
        runtime.consider("old", _context(), _OPTIONS, _TARGETS, end, _NOW)
        task = runtime._task
        await started.wait()
        runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, _NOW)
        (timeout,) = timers
        timeout()
        runtime.refresh.assert_not_called()
        assert runtime.status == "ai_waiting"
        release.set()
        await task
        runtime.refresh.assert_called_once_with()

    asyncio.run(run())


@pytest.mark.parametrize("provider_drains", [False, True])
def test_provider_cancellation_leaves_no_pending_response_or_failure(monkeypatch, provider_drains) -> None:
    async def run():
        started = asyncio.Event()

        async def response(*_):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if not provider_drains:
                    raise
                return _decode(_reply())

        monkeypatch.setattr(ai_runtime, "async_request_schedule", response)
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, Mock())
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        task = runtime._task
        await started.wait()
        if provider_drains:
            assert runtime.stop() is task
            await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not runtime.pending
        assert not await runtime.async_wait_for_response()
        assert runtime.status == ("ai_disabled" if provider_drains else "ai_waiting")
        runtime.refresh.assert_not_called()

    asyncio.run(run())


def test_routine_response_does_not_replace_authority_until_publication(monkeypatch) -> None:
    async def run() -> None:
        clock = [_NOW, 0]
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: clock[1])
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: clock[0])
        monkeypatch.setattr(ai_runtime, "async_request_schedule", AsyncMock(side_effect=[
            _decode(_reply(_action())), _decode(_reply()),
        ]))
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
        end = _NOW + timedelta(hours=1)
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, _NOW)
        await runtime._task
        original = runtime.decision
        runtime.accepted(original.revision)
        clock[:] = [_NOW + timedelta(minutes=15), 900]
        assert runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, clock[0]) is original
        await runtime._task
        candidate = runtime.decision
        assert candidate.revision != original.revision
        assert runtime.valid(original.revision, clock[0], published_only=True)
        assert not runtime.valid(candidate.revision, clock[0], published_only=True)
        runtime.accepted(candidate.revision)
        assert runtime.valid(candidate.revision, clock[0], published_only=True)
        assert not runtime.valid(original.revision, clock[0], published_only=True)

    asyncio.run(run())


def test_provider_deadline_keeps_unexpired_published_authority_while_late_work_drains(monkeypatch) -> None:
    monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: _NOW)
    async def run() -> None:
        finish = asyncio.Event()
        notified = asyncio.Event()

        async def delayed(*_):
            await finish.wait()
            return _decode(_reply())

        monkeypatch.setattr(ai_runtime, "async_request_schedule", delayed)
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, notified.set)
        runtime.identity = "steady"
        runtime.decision = ai_runtime.Decision(3, _decode(_reply(_action())), _NOW + timedelta(minutes=10))
        runtime.accepted(3)
        runtime.consider("steady", _context(), {**_OPTIONS, CONF_AI_TIMEOUT_SECONDS: 1},
                         _TARGETS, _NOW + timedelta(hours=1), _NOW)
        task = runtime._task
        await asyncio.wait_for(notified.wait(), timeout=3)
        assert runtime.pending and runtime.status == "ai_timeout"
        assert runtime.valid(3, _NOW, published_only=True)
        assert await asyncio.wait_for(runtime.async_wait_for_response(), timeout=0.1)
        finish.set()
        await task
        assert not runtime.pending and runtime.decision is runtime.published

    asyncio.run(run())


def test_startup_cannot_accept_a_published_plan_retired_while_waiting_for_ai() -> None:
    async def run() -> None:
        coordinator = SimpleNamespace(
            options={CONF_DECISION_SOURCE: "ai"}, data=object(),
            ai_planning=SimpleNamespace(async_wait_for_response=AsyncMock(return_value=False)),
            _mark_forced_refresh=Mock(), _resume_ev_capacity_after_validation=Mock(),
            _ai_plan_current=Mock(return_value=False),
        )

        async def publish():
            coordinator._last_startup_auto_recovery_validation = {"committed": True, "safe": True}

        coordinator.async_refresh = publish
        assert await _async_run_startup_auto_recovery_validation(coordinator) == (
            False, "validation_ai_schedule_unavailable",
        )
        assert not coordinator._startup_auto_recovery_validation_active
        coordinator._resume_ev_capacity_after_validation.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize(("closed", "identity", "targets", "end", "reason"), [
    (True, "steady", _TARGETS, _NOW + timedelta(hours=1), "ai_disabled"),
    (False, "steady", {}, _NOW + timedelta(hours=1), "ai_no_eligible_inputs"),
    (False, None, _TARGETS, _NOW + timedelta(hours=1), "ai_input_fingerprint_unavailable"),
    (False, "steady", _TARGETS, _NOW, "ai_forecast_horizon_expired"),
])
def test_ai_admission_reports_why_it_skips_a_schedule(closed, identity, targets, end, reason) -> None:
    spawn = Mock()
    runtime = ai_runtime.AIPlanningRuntime(None, spawn, Mock())
    runtime.closed = closed
    runtime.published = runtime.decision = ai_runtime.Decision(
        1, _decode(_reply()), _NOW + timedelta(minutes=15),
    )

    assert runtime.consider(identity, _context(), _OPTIONS, targets, end, _NOW) is None
    assert runtime.status == reason
    assert not runtime.valid(1, _NOW)
    spawn.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "expected", "retained"),
    [
        (ScheduleError("ai_timeout"), "ai_timeout", True),
        (ScheduleError("ai_provider_failed"), "ai_provider_failed", True),
        (AttributeError("bad response"), "ai_request_failed", False),
    ],
)
def test_pending_refresh_retains_decision_only_for_outages(
    monkeypatch, failure, expected, retained,
) -> None:
    async def run() -> None:
        clock = [_NOW, 0]
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: clock[1])
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: clock[0])
        calls: list[asyncio.Task] = []
        pending = asyncio.Event()
        notice = []
        current = _context()

        async def request(*_):
            if len(calls) == 1:
                return _decode(_reply(_action()))
            await pending.wait()
            raise failure

        def spawn(job):
            task = asyncio.create_task(job)
            calls.append(task)
            return task

        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        runtime = ai_runtime.AIPlanningRuntime(None, spawn, lambda: notice.append(1))
        end = _NOW + timedelta(hours=1)
        assert runtime.consider("same", current, _OPTIONS, _TARGETS, end, _NOW) is None
        await calls[0]
        decision = runtime.decision
        assert decision is not None
        runtime.accepted(decision.revision)
        clock[:] = [_NOW + timedelta(minutes=15), 900]
        assert runtime.consider("same", current, _OPTIONS, _TARGETS, end, clock[0]) is decision
        assert runtime.pending and runtime.valid(decision.revision, clock[0])
        pending.set()
        await calls[1]
        assert runtime.valid(decision.revision, clock[0]) is retained
        assert not runtime.valid(decision.revision, decision.expires)
        assert runtime.status == expected
        assert len(calls) == len(notice) == 2

    asyncio.run(run())


def test_pending_response_is_discarded_when_material_inputs_change(monkeypatch) -> None:
    async def run() -> None:
        runtime_tasks = []
        pending = asyncio.Event()
        notices = []

        async def request(*_):
            await pending.wait()
            return _decode(_reply())

        def spawn(job):
            task = asyncio.create_task(job)
            runtime_tasks.append(task)
            return task

        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: 60)
        runtime = ai_runtime.AIPlanningRuntime(None, spawn, lambda: notices.append(1))
        end = _NOW + timedelta(hours=1)
        runtime.consider("old", _context(), _OPTIONS, _TARGETS, end, _NOW)
        runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, _NOW)
        pending.set()
        assert not await runtime.async_wait_for_response()
        assert runtime.decision is None and not runtime.pending
        assert runtime.identity == "new" and len(runtime_tasks) == len(notices) == 1
        assert runtime.wake_at(_NOW) == _NOW + timedelta(minutes=5)
        runtime.stop()
        assert runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, _NOW) is None

    asyncio.run(run())


@pytest.mark.parametrize("provider_error", [ScheduleError("ai_provider_unavailable"), RuntimeError("provider failed")])
def test_superseded_provider_failure_does_not_back_off_a_new_request(monkeypatch, provider_error) -> None:
    async def run() -> None:
        elapsed = [0]
        release = asyncio.Event()
        requests = 0

        async def request(*_):
            nonlocal requests
            requests += 1
            if requests == 1:
                await release.wait()
                raise provider_error
            return _decode(_reply())

        def now():
            return _NOW + timedelta(seconds=elapsed[0])

        monkeypatch.setattr(ai_runtime, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", now)
        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
        end = _NOW + timedelta(hours=1)
        runtime.consider("old", _context(), _OPTIONS, _TARGETS, end, now())
        runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, now())
        release.set()
        assert not await runtime.async_wait_for_response()
        assert runtime.status == "ai_waiting"
        assert runtime.wake_at(now()) == _NOW + timedelta(minutes=5)

        elapsed[0] = 300
        runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, now())
        assert await runtime.async_wait_for_response()
        assert requests == 2

    asyncio.run(run())


def test_expired_provider_evidence_cannot_be_published_and_retries_after_backoff(monkeypatch) -> None:
    async def run() -> None:
        elapsed = [0]
        response = asyncio.Event()
        request_started = asyncio.Event()

        async def request(*_):
            request_started.set()
            await response.wait()
            return _decode(_reply())

        def now():
            return _NOW + timedelta(seconds=elapsed[0])

        monkeypatch.setattr(ai_runtime, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", now)
        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
        end = _NOW + timedelta(hours=1)
        evidence_until = _NOW + timedelta(seconds=5)
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now(), evidence_until=evidence_until)
        await request_started.wait()
        elapsed[0] = 5
        response.set()
        assert not await runtime.async_wait_for_response()
        assert runtime.status == "ai_evidence_expired"
        assert runtime.published is None

        elapsed[0] = 300
        runtime.request_replan()
        assert runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now()) is None
        assert not runtime.pending
        assert runtime.wake_at(now()) == _NOW + timedelta(minutes=15)

        evidence_until = _NOW + timedelta(minutes=16)
        elapsed[0] = 900
        runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now(), evidence_until=evidence_until)
        assert await runtime.async_wait_for_response()
        decision = runtime.decision
        assert decision is not None
        runtime.accepted(decision.revision)
        assert runtime.wake_at(now()) == evidence_until

        elapsed[0] = 960
        assert runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now()) is None
        assert runtime.status == "ai_expired"
        assert not runtime.valid(decision.revision, now(), published_only=True)

    asyncio.run(run())


def test_provider_retry_never_shortens_the_configured_refresh_interval(monkeypatch) -> None:
    async def run() -> None:
        elapsed = 0
        requests = 0

        def now():
            return _NOW + timedelta(seconds=elapsed)

        async def request(*_):
            nonlocal requests
            requests += 1
            if requests == 1:
                raise ScheduleError("ai_provider_unavailable")
            return _decode(_reply())

        monkeypatch.setattr(ai_runtime, "monotonic", lambda: elapsed)
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", now)
        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 90}
        runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
        end = _NOW + timedelta(hours=3)
        runtime.consider("steady", _context(), options, _TARGETS, end, now())
        assert not await runtime.async_wait_for_response()

        elapsed = 3600
        runtime.consider("steady", _context(), options, _TARGETS, end, now())
        assert not runtime.pending
        assert runtime.wake_at(now()) == _NOW + timedelta(minutes=90)
        elapsed = 5400
        runtime.consider("steady", _context(), options, _TARGETS, end, now())
        assert await runtime.async_wait_for_response()
        assert requests == 2

    asyncio.run(run())


def test_manual_replan_respects_minimum_call_interval_and_pending_shutdown(monkeypatch) -> None:
    async def run() -> None:
        elapsed = [0]
        notices = []
        tasks = []
        waiting = asyncio.Event()
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: elapsed[0])
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: _NOW + timedelta(seconds=elapsed[0]))

        async def request(*args):
            if len(tasks) > 1:
                await waiting.wait()
            return _decode(_reply())

        def spawn(job):
            task = asyncio.create_task(job)
            tasks.append(task)
            return task

        monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
        runtime = ai_runtime.AIPlanningRuntime(None, spawn, lambda: notices.append(1))
        expires = _NOW + timedelta(hours=1)
        assert not await runtime.async_wait_for_response()
        runtime.consider("same", _context(), _OPTIONS, _TARGETS, expires, _NOW)
        await tasks[0]
        first = runtime.decision
        assert first is not None
        runtime.request_replan()
        elapsed[0] = 299
        assert runtime.consider("same", _context(), _OPTIONS, _TARGETS, expires, _NOW) is first
        assert len(tasks) == 1
        elapsed[0] = 300
        assert runtime.consider("same", _context(), _OPTIONS, _TARGETS, expires, _NOW) is first
        await asyncio.sleep(0)
        runtime.stop()
        with pytest.raises(asyncio.CancelledError):
            await tasks[1]
        assert not runtime.pending and not runtime.valid(first.revision, _NOW)
        assert len(notices) == 1

    asyncio.run(run())


@pytest.mark.parametrize("dispatch", ["confirmed", "compensated", "uncertain"])
def test_enphase_ai_window_persists_until_profile_restoration_is_confirmed(tmp_path, monkeypatch, dispatch) -> None:
    async def run() -> None:
        now = [_NOW]
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: now[0])
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-profile")
        await store.async_load()
        entity = "select.enphase_profile"
        baseline, requested = "AI Optimisation", "Self Consumption"
        profile_options = [baseline, requested, "Full Backup"]
        hass.states.async_set(entity, baseline, {"options": profile_options})
        entry_data = {
            CONF_ENPHASE_PROFILE: entity, CONF_ENPHASE_AI_PROFILE: baseline,
            CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: requested,
        }
        options = {**_OPTIONS, CONF_DRY_RUN: False, CONF_ENPHASE_CONTROL_ENABLED: True}
        executor = Executor(store, hass=hass, entry_data=entry_data, options=options)
        await store.async_save_production({
            "armed": True, "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": production_evidence_fingerprint(entry_data, options),
        })
        commands = []
        ownership_at_dispatch = []
        end = _NOW + timedelta(minutes=30)

        async def set_profile(call) -> None:
            profile = call.data["option"]
            commands.append(profile)
            if profile == requested:
                persisted = PlannerStore(hass, "ai-profile")
                await persisted.async_load()
                ownership_at_dispatch.append(persisted.data["ownership"])
            if profile == baseline and dispatch == "uncertain" and now[0] < end:
                raise RuntimeError("compensation failed before applying")
            hass.states.async_set(entity, profile, {"options": profile_options}, context=call.context)
            if profile == requested and dispatch != "confirmed":
                raise RuntimeError("write failed after applying")

        hass.services.async_register("select", "select_option", set_profile)
        plan, _ = project(DryRunPlanner(options), _context(), _decode(_reply()), status="ai_accepted")
        action = PlanAction(
            "ai-profile", plan.plan_id, _NOW, end, ActionAsset.ENPHASE, ActionKind.SET_PROFILE,
            {"profile": requested, AI_WINDOW: _NOW.isoformat(), AI_END: end.isoformat()}, [], [], 1.0, 1.0,
        )
        plan = replace(plan, actions=[action], mode=PlannerMode.ACTIVE_HEALTHY)
        try:
            await executor.async_evaluate(plan, plan_is_current=lambda: True)
            outcome = store.data["execution_audit"][-1]
            initial_commands = [requested] if dispatch == "confirmed" else [requested, baseline]
            assert commands == initial_commands, outcome
            [dispatch_ownership] = ownership_at_dispatch
            assert active_ends(dispatch_ownership) == {"battery": end}
            assert dispatch_ownership["enphase_profile"] == baseline
            assert outcome["result"] == (OutcomeResult.APPLIED if dispatch == "confirmed" else OutcomeResult.FAILED)
            assert outcome["command_sent"] is True

            persisted = PlannerStore(hass, "ai-profile")
            await persisted.async_load()
            if dispatch == "compensated":
                assert not persisted.data["ownership"]
                assert hass.states.get(entity).state == baseline
                return
            assert active_ends(persisted.data["ownership"]) == {"battery": end}
            record = persisted.data["ownership"]["ai_control_ends"][ActionAsset.ENPHASE]
            assert (record.get("confirmed") is True) == (dispatch == "confirmed")
            assert (record["entity_id"], record["service"]) == (entity, "select.select_option")
            assert hass.states.get(entity).state == requested

            now[0] = end
            reopened_executor = Executor(persisted, hass=hass, entry_data=entry_data, options=options)
            await async_finish_ends(reopened_executor, end)
            assert commands == [*initial_commands, baseline]
            assert hass.states.get(entity).state == baseline
            assert not persisted.data["ownership"]
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_superseded_ai_export_clears_durable_intent_before_gateway_dispatch(monkeypatch, request) -> None:
    gateway = request.getfixturevalue("export_setup")

    async def run() -> None:
        options = {**EXPORT_OPTIONS, CONF_DRY_RUN: False}
        executor = Executor(gateway.store, hass=gateway.hass, entry_data=EXPORT_DATA, options=options)
        await gateway.store.async_save_production({
            "armed": True, "dry_run_ready_cycles": 3,
            "dry_run_evidence_fingerprint": production_evidence_fingerprint(EXPORT_DATA, options),
        })
        now = gateway.clock["now"]
        action = export_action(gateway)
        action.desired_state.update({AI_WINDOW: now.isoformat(), AI_END: action.execute_not_after.isoformat()})
        flush = gateway.store.async_flush
        current = True

        async def flush_then_supersede() -> None:
            nonlocal current
            await flush()
            if not gateway.control.state.get("pending"):
                return
            ownership = gateway.store.data["ownership"]
            record = ownership["ai_control_ends"][ActionAsset.ENPHASE_EXPORT_LIMIT]
            assert record["tariff_block"] == action.desired_state["tariff_block"]
            assert active_ends(ownership) == {"export": action.execute_not_after}
            current = False

        monkeypatch.setattr(gateway.store, "async_flush", flush_then_supersede)
        result = await executor.async_execute_export_limit(
            action, now, dispatch_guard=lambda: None if current else "plan_superseded_before_dispatch",
        )
        assert result == (OutcomeResult.REJECTED, "plan_superseded_before_dispatch", False)
        assert not gateway.calls
        assert not active_ends(gateway.store.data["ownership"])
        assert not gateway.control.state.get("baseline")
        assert not gateway.control.state.get("pending")

    asyncio.run(run())


@pytest.mark.parametrize(
    ("asset", "kind", "target", "key", "owned"),
    [
        (ActionAsset.EV, ActionKind.EV_SCHEDULE, "vehicle", "ev_smart_charging_state", {"switch.charger": "off"}),
        (ActionAsset.DAIKIN, ActionKind.SET_HVAC, "climate", "hvac_control", {"phase": "preconditioning"}),
        (ActionAsset.ENPHASE, ActionKind.SET_PROFILE, "battery", "enphase_profile", "Prior profile"),
        (ActionAsset.ENPHASE_EXPORT_LIMIT, ActionKind.SET_EXPORT_LIMIT, "export", "enphase_export_limit",
         {"baseline": {"watts": None}}),
    ],
)
def test_durable_end_reopens_from_store_and_releases_only_its_area(tmp_path, asset, kind, target, key, owned) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-schedule")
        await store.async_load()
        await store.async_save_ownership({key: owned})
        plan, _ = project(DryRunPlanner(_OPTIONS), _context(), _decode(_reply(_action())), status="ai_accepted")
        executor = SimpleNamespace(store=store)
        action = replace(plan.actions[0], asset=asset, kind=kind)
        assert await async_reserve_end(executor, action, _NOW)
        assert not await async_reserve_end(executor, action, _NOW)
        reopened = PlannerStore(hass, "ai-schedule")
        await reopened.async_load()
        end = _NOW + timedelta(minutes=35)
        assert active_ends(reopened.data["ownership"]) == {target: end}

        async def restore(restored_asset, reason):
            assert restored_asset == asset and reason == "ai_control_window_ended"
            await reopened.async_save_ownership({
                name: value for name, value in reopened.data["ownership"].items() if name != key
            })

        executor = SimpleNamespace(store=reopened, async_restore_device_control=AsyncMock(side_effect=restore))
        await async_finish_ends(executor, end - timedelta(seconds=1))
        executor.async_restore_device_control.assert_not_called()
        await async_finish_ends(executor, end)
        executor.async_restore_device_control.assert_awaited_once()
        assert not active_ends(reopened.data["ownership"])
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("interruption", [
    "staged_revocation", "commit_failed", "source_changes_after_authorization", "queued_update", "concurrent_update",
])
def test_restart_recovers_the_latest_durable_continuation(tmp_path, monkeypatch, interruption) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-continuation")
        await store.async_load()
        await store.async_save_ownership({
            "ev_smart_charging_command_entity_id": "switch.charger",
            "manual_hvac_override_expires_at": (_NOW + timedelta(hours=1)).isoformat(),
        })
        plan, _ = project(DryRunPlanner(_OPTIONS), _context(), _decode(_reply(_action())), status="ai_accepted")
        executor = SimpleNamespace(store=store, ai_continuation_verified=lambda *_: True)
        action = plan.actions[0]
        prior = datetime.fromisoformat(action.desired_state[AI_END])
        assert await async_reserve_end(executor, action, _NOW)
        longer = prior + timedelta(minutes=15)
        continuation = replace(action, desired_state={
            **action.desired_state,
            AI_CONTINUATION: prior.isoformat(),
            AI_END: longer.isoformat(),
        })
        current = True
        writes = 0
        save = store._store.async_save

        async def clear_override():
            next_ownership = dict(store.data["ownership"])
            next_ownership.pop("manual_hvac_override_expires_at")
            with store.defer_save():
                await store.async_save_ownership(next_ownership)

        async def save_with_restart(data):
            nonlocal current, writes
            writes += 1
            if interruption == "commit_failed" and writes == 3:
                raise OSError("final write failed")
            await save(data)
            if interruption == "staged_revocation" and _PENDING_EV_RELEASE_RECOVERY in data:
                reopened = PlannerStore(hass, "ai-continuation")
                await reopened.async_load()
                assert active_ends(reopened.data["ownership"]) == {"vehicle": prior}
                current = False
            if interruption == "source_changes_after_authorization" and writes == 3:
                current = False
                assert active_ends(store.data["ownership"]) == {"vehicle": prior}
                reopened = PlannerStore(hass, "ai-continuation")
                await reopened.async_load()
                assert active_ends(reopened.data["ownership"]) == {"vehicle": longer}
            if interruption == "concurrent_update" and writes == 3:
                await clear_override()

        monkeypatch.setattr(store._store, "async_save", save_with_restart)

        async def extend():
            return await async_continue_end(executor, continuation, now=lambda: _NOW, current=lambda: current)

        if interruption == "commit_failed":
            with pytest.raises(OSError, match="final write failed"):
                await extend()
        elif interruption == "queued_update":
            async with store._save_lock:
                task = asyncio.create_task(extend())
                await asyncio.sleep(0)
                await clear_override()
            assert not await task
            assert writes == 0
            await store.async_flush()
        elif interruption == "source_changes_after_authorization":
            assert await extend()
            assert not current
        else:
            assert not await extend()
        expected = longer if interruption == "source_changes_after_authorization" else prior
        assert active_ends(store.data["ownership"]) == {"vehicle": expected}
        reopened = PlannerStore(hass, "ai-continuation")
        await reopened.async_load()
        assert active_ends(reopened.data["ownership"]) == {"vehicle": expected}
        if interruption in {"queued_update", "concurrent_update"}:
            assert "manual_hvac_override_expires_at" not in reopened.data["ownership"]
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_explicit_manual_ev_start_takes_priority_over_previous_ai_end(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-manual")
        await store.async_save_ownership({"ev_smart_charging_state": {"switch.charger": "off"}})
        executor = SimpleNamespace(store=store, async_restore_device_control=AsyncMock())
        context = _context()
        plan, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
        assert await async_reserve_end(executor, plan.actions[0], _NOW)
        end = datetime.fromisoformat(_action()["end"])
        context.active_overrides = [Override("manual_ev_charging", "button", None, "manual_start")]
        await async_finish_ends(executor, end, context)
        executor.async_restore_device_control.assert_not_called()
        assert not active_ends(store.data["ownership"])
        assert store.data["ownership"]["ev_smart_charging_state"]
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_closeout_failure_does_not_delay_other_inherited_releases(tmp_path) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-inherited")
        await store.async_save_ownership({
            "ev_smart_charging_command_entity_id": "switch.charger",
            "enphase_profile": "Prior profile",
        })
        attempted = []

        async def restore(asset, _):
            attempted.append(asset)
            if asset == ActionAsset.EV:
                raise OSError
            remaining = dict(store.data["ownership"])
            remaining.pop("enphase_profile")
            await store.async_save_ownership(remaining)

        executor = SimpleNamespace(store=store, async_restore_device_control=restore)
        await async_schedule_inherited_release(executor, _NOW)
        assert active_ends(store.data["ownership"]) == {"vehicle": _NOW, "battery": _NOW}
        await async_finish_ends(executor, _NOW)
        assert attempted == [ActionAsset.EV, ActionAsset.ENPHASE]
        assert active_ends(store.data["ownership"]) == {"vehicle": _NOW}
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("asset", "key", "owned", "unsafe_inputs"),
    [
        (ActionAsset.DAIKIN, "hvac_control", {"phase": "preconditioning"},
         {"occupancy_state": OccupancyState.UNKNOWN}),
        (ActionAsset.ENPHASE, "enphase_profile", "Prior Profile", {"current_battery_soc_percent": 1}),
        (ActionAsset.EV, "ev_smart_charging_state", {"switch.charger": "off"}, {"current_ev_soc_percent": 80}),
    ],
)
def test_local_safety_releases_ai_ownership_before_scheduled_end(
    tmp_path, asset, key, owned, unsafe_inputs,
) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-safety")
        await store.async_save_ownership({key: owned})
        restore = AsyncMock()
        executor = SimpleNamespace(store=store, options=_OPTIONS, async_restore_device_control=restore)
        context = _context()
        plan, _ = project(DryRunPlanner(_OPTIONS), context, _decode(_reply(_action())), status="ai_accepted")
        action = replace(plan.actions[0], asset=asset)
        assert await async_reserve_end(executor, action, _NOW)
        await async_finish_ends(executor, _NOW + timedelta(minutes=1), context)
        restore.assert_not_called()
        await async_finish_ends(executor, _NOW + timedelta(minutes=2), replace(context, **unsafe_inputs))
        restore.assert_awaited_once_with(asset, "ai_control_window_ended")
        assert active_ends(store.data["ownership"])
        await hass.async_stop(force=True)

    asyncio.run(run())


def test_request_includes_only_qualified_thermal_and_forecast_metrics() -> None:
    from custom_components.ha_energy_planner.ai_schedule import forecast_errors

    context = _context()
    context.current_hvac_mode = "private"
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 24
    context.current_hvac_temperature_c = 18
    context.ai_power_kw = {"grid": -2, "battery": 1, "hvac": 1.4, "private": 123}
    context.ai_forecast_errors = forecast_errors({"pv_forecast_kw": {"buckets": {
        "0": {"enabled": True, "calibrated_abs_pct_error_sum": 0.3, "holdout_sample_count": 3},
        "1": {"raw_abs_pct_error_sum": 0.5, "holdout_sample_count": 1},
        "2": {},
    }}}, {"status": "ready", "validation": {"mae_kw": 0.4}})
    context.climate_inputs["thermal_model"] = {"sources": {"head": {"buckets": {
        "heat": {"last_at": _NOW.isoformat(), "count": 15, "minutes": 100, "rate_c_per_hour": 2},
    }}}}
    context.climate_engine = {"modes": {"heat": {"ready": True}}, "model": {
        "physical": {"heat": {"active_power": 1.5}, "cool": {"active_power": 4}},
    }}
    payload = instructions(context, _OPTIONS, {"heat": "climate", "cool": "climate"})
    assert "private" not in payload
    data = request_snapshot(payload)
    assert data["live_kw"]["grid"] == -2
    assert data["forecast_quality"]["solar_holdout_mape_percent"] == 20
    assert data["forecast_quality"]["load_validation_mae_kw"] == 0.4
    assert data["climate"]["live_kw"] == 1.4
    assert data["climate"]["learned"]["heat"]["mean_active_kw"] == 1.5
    assert data["climate"]["learned"]["heat"]["zones"][0]["rate_c_per_hour"] == 2
    assert data["climate"]["learned"]["cool"]["mean_active_kw"] is None


def _runtime_with_history(monkeypatch):
    request = AsyncMock(return_value=_decode(_reply()))
    monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: _NOW)
    monkeypatch.setattr(ai_runtime, "async_request_schedule", request)
    runtime = ai_runtime.AIPlanningRuntime(None, asyncio.create_task, lambda: None)
    runtime.provider = "ai_task.test"
    runtime.decision = ai_runtime.Decision(1, _decode(_reply(_action())), _NOW + timedelta(minutes=1))
    runtime.accepted(1)
    runtime.reject("ai_ev_price_limit")
    return runtime, request


def test_ai_continuity_is_advisory_and_excludes_raw_history(monkeypatch) -> None:
    from custom_components.ha_energy_planner.ai_schedule import recent_results

    async def run() -> None:
        runtime, _ = _runtime_with_history(monkeypatch)
        context = _context()
        record = {"decision_source": "ai", "kind": "ev_start", "attempted_at": _NOW.isoformat(),
                  "result": "applied", "reason": "private", "service_target": "switch.private"}
        context.ai_results = recent_results([
            record, {**record, "result": "private"}, {**record, "decision_source": "deterministic"},
            {**record, "attempted_at": (_NOW - timedelta(days=2)).isoformat()}, {**record, "attempted_at": "bad"},
        ], _NOW)
        assert runtime.consider("changed", context, _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW) is None
        await runtime._task
        payload = instructions(context, _OPTIONS, _TARGETS)
        assert "private" not in payload
        history = request_snapshot(payload)["continuity"]
        assert history["last_rejection"] == "ai_ev_price_limit"
        assert history["previous_windows"][0]["operation"] == "charge_ev"
        assert history["recent_results"] == [{"kind": "ev_start", "result": "applied", "at": _NOW.isoformat()}]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["disable", "provider"])
def test_ai_continuity_clears_windows_and_rejections(monkeypatch, change: str) -> None:
    async def run() -> None:
        runtime, request = _runtime_with_history(monkeypatch)
        options = dict(_OPTIONS)
        if change == "disable":
            runtime.reset("ai_disabled")
        else:
            options[CONF_AI_PLANNING_PROVIDER] = "ai_task.other"
        runtime.consider("new", _context(), options, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        await runtime._task
        request.assert_awaited_once()
        sent = request.await_args.args[2]
        history = request_snapshot(instructions(sent, options, _TARGETS))["continuity"]
        assert history["last_rejection"] is None
        assert history["previous_windows"] == []

    asyncio.run(run())


def test_invalid_optional_errors_do_not_break_planning() -> None:
    from custom_components.ha_energy_planner.ai_schedule import forecast_errors

    assert forecast_errors({"pv_forecast_kw": {"buckets": {"0": None}}}, {"validation": None}) == {
        "solar_holdout_mape_percent": None, "load_validation_mae_kw": None,
    }


@pytest.mark.parametrize("expired", [True, False])
def test_ai_preparation_does_not_send_expired_or_obsolete_requests(monkeypatch, expired: bool) -> None:
    from homeassistant.components import ai_task

    async def run() -> None:
        generate = AsyncMock()
        monkeypatch.setattr(ai_task, "async_generate_data", generate)
        prepare = AsyncMock(return_value="prepared")
        hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="ready")),
            services=SimpleNamespace(has_service=lambda *_: True), async_add_executor_job=prepare,
        )
        deadline = asyncio.get_running_loop().time() + (-1 if expired else 10)
        with pytest.raises(ScheduleError, match="ai_timeout" if expired else "ai_provider_unavailable"):
            await async_request_schedule(
                hass, "ai_task.test", _context(), _OPTIONS, {"heat": "climate"},
                _NOW + timedelta(hours=1), deadline, lambda: False,
            )
        prepare.assert_awaited_once()
        generate.assert_not_awaited()

    asyncio.run(run())
