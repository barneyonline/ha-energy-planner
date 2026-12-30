"""Exercise the AI Task contract, joint admission and local runtime fences."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock

import pytest
from ai_schedule_test_helpers import mixed_site_snapshot, powercalc_afternoon, request_snapshot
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
    control_windows,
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
    CONF_COMMAND_RATE_LIMIT_SECONDS,
    CONF_DAIKIN_POWER,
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
    CONF_HVAC_IRRADIANCE,
    CONF_HVAC_IRRADIANCE_FORECAST,
    CONF_PLANNER_ENABLED,
    CONF_PRICE_FRESHNESS_MINUTES,
    CONF_PV_FORECAST,
    DEFAULT_OPTIONS,
)
from custom_components.ha_energy_planner.coordinator import (
    EnergyPlannerCoordinator,
    _ai_request_targets,
    _confirmed_export_hold,
    _decision_input_fingerprint,
    _PlanExecution,
)
from custom_components.ha_energy_planner.executor import Executor, _inside_execution_window
from custom_components.ha_energy_planner.inputs import InputManager, _TariffInput
from custom_components.ha_energy_planner.models import (
    ActionAsset,
    ActionKind,
    AIEvidence,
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
    **DEFAULT_OPTIONS,
    CONF_PLANNER_ENABLED: True,
    CONF_DRY_RUN: True,
    CONF_EV_CONTROL_ENABLED: True,
    CONF_AI_PLANNING_PROVIDER: "ai_task.test",
}


def _context() -> DecisionContext:
    return DecisionContext(
        created_at=_NOW,
        plan_id="local-plan-id",
        current_battery_soc_percent=60,
        current_ev_soc_percent=40,
        occupancy_state=OccupancyState.OCCUPIED,
        input_health=InputHealth.HEALTHY,
        ev_connected=True,
        ev_charging=False,
        ev_target_soc_percent=80,
        ev_ready_by="07:00",
        ev_vehicle_id="private-vehicle-id",
        slots=[DecisionSlot(_NOW + i * timedelta(minutes=5), 0.15, 0.05, 0.2, 1.1) for i in range(12)],
    )


def _action() -> dict[str, str]:
    return {
        "operation": "charge_ev",
        "target": "vehicle",
        "start": (_NOW + timedelta(minutes=5)).isoformat(),
        "end": (_NOW + timedelta(minutes=35)).isoformat(),
    }


def _reply(*rows: dict[str, object]) -> dict[str, object]:
    return {
        "data": {
            "version": 1,
            "outcome": "schedule" if rows else "no_action",
            "rationale": "ready_by" if rows else "no_opportunity",
            "actions": list(rows),
        }
    }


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
        decode_schedule(
            _reply(
                {
                    **_action(),
                    "operation": "cool",
                    "target": "climate",
                    "temperature_c": temperature,
                }
            ),
            targets={"cool": "climate"},
            start=_NOW,
            end=_NOW + timedelta(hours=1),
        )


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
    context.export_limit = {
        "blocks": [
            {"start": (_NOW - timedelta(minutes=5)).isoformat(), "end": _action()["end"], "watts": 0},
        ]
    }
    payload = instructions(context, _OPTIONS, {"cool": "climate", "export_limit": "export"})
    captured = request_snapshot(payload)
    assert "private" not in payload
    assert captured["climate"]["zone_temperatures_c"] == [23]
    assert captured["zone_limits"]["climate_offered"] is True
    assert captured["export_intervals"] == [[_NOW.isoformat(), _action()["end"], "zero"]]
    monkeypatch.setattr("custom_components.ha_energy_planner.ai_schedule.MAX_REQUEST_BYTES", 1)
    with pytest.raises(ScheduleError, match="ai_request_too_large"):
        instructions(context, _OPTIONS, _TARGETS)


@pytest.mark.parametrize("configured_seconds", [300, 1200])
def test_export_request_uses_the_local_minimum_remaining_window(configured_seconds: int) -> None:
    context = _context()
    minimum = max(900, configured_seconds)
    expired_start = _NOW - timedelta(minutes=15)
    short_end = _NOW + timedelta(seconds=minimum - 1)
    next_end = short_end + timedelta(minutes=30)
    context.export_limit = {
        "blocks": [
            {"start": expired_start.isoformat(), "end": short_end.isoformat(), "watts": 0},
            {"start": short_end.isoformat(), "end": next_end.isoformat(), "watts": None},
        ]
    }

    payload = instructions(
        context, {**_OPTIONS, CONF_COMMAND_RATE_LIMIT_SECONDS: configured_seconds}, {"export_limit": "export"}
    )
    captured = request_snapshot(payload)
    assert captured["export_min_hold_seconds"] == minimum
    assert captured["export_intervals"] == [[short_end.isoformat(), next_end.isoformat(), "disabled"]]
    assert "one listed export interval" in payload
    assert len(context.export_limit["blocks"]) == 2


@pytest.mark.parametrize("no_action", [False, True])
def test_core_ai_task_schedule_round_trip(tmp_path, no_action) -> None:
    """Use Core's AI Task helper without putting the raw prompt on the event bus."""

    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        hass.states.async_set("ai_task.test", "ready")
        response = (
            _reply()
            if no_action
            else _reply(
                _action(),
                {
                    **_action(),
                    "start": (_NOW + timedelta(minutes=40)).isoformat(),
                    "end": (_NOW + timedelta(minutes=55)).isoformat(),
                },
            )
        )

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
            supported_features=AITaskEntityFeature.GENERATE_DATA,
            internal_async_generate_data=request,
        )
        hass.data[DATA_COMPONENT] = SimpleNamespace(
            get_entity=lambda name: provider if name == "ai_task.test" else None,
        )
        hass.data[DATA_PREFERENCES] = SimpleNamespace(gen_data_entity_id=None)
        services.async_setup_services(hass)
        events = []
        hass.bus.async_listen(EVENT_CALL_SERVICE, lambda event: events.append(event.data))
        result = await async_request_schedule(
            hass,
            "ai_task.test",
            _context(),
            _OPTIONS,
            {"cool": "climate"} if no_action else _TARGETS,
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
        reason = {
            "unavailable": "ai_provider_unavailable",
            "exception": "ai_provider_failed",
            "timeout": "ai_timeout",
            "late": "ai_timeout",
        }
        with pytest.raises(ScheduleError, match=reason[provider_result]):
            await async_request_schedule(hass, "ai_task.test", _context(), options, _TARGETS, _NOW + timedelta(hours=1))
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
        DryRunPlanner(_OPTIONS),
        context,
        _decode(_reply()),
        status="ai_accepted",
        revision=1,
    )
    assert deterministic.created_at == ai.created_at == context.created_at
    assert deterministic.preview == ai.preview
    assert deterministic.actions
    assert ai.actions == []
    assert ai.device_plans["ev"]["ai_readiness"]["shortfall_percent"] == 40
    assert projected is not context


@pytest.mark.parametrize("invalid_mode", [False, True])
def test_estimated_climate_does_not_acquire_an_unrelated_lifecycle_action(monkeypatch, invalid_mode) -> None:
    context, options = powercalc_afternoon(_NOW)
    planner = DryRunPlanner(options)
    off = planner.hvac_policy._hvac_away_off_action(context, _NOW, _NOW + timedelta(minutes=5))
    if invalid_mode:
        off.desired_state["phase"] = "preconditioning"
    monkeypatch.setattr(planner.hvac_policy, "_hvac_lifecycle_actions", Mock(return_value=[off]))
    plan, _ = project(planner, context, _decode(_reply()), status="ai_accepted")
    assert not plan.actions


def test_estimated_climate_alone_cannot_authorize_ai_preparation() -> None:
    context, options = powercalc_afternoon(_NOW)
    options[CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED] = False
    context.export_limit = {}
    targets = _ai_request_targets(context, options)
    assert not targets
    spawn = Mock()
    runtime = ai_runtime.AIPlanningRuntime(None, spawn, Mock())
    assert runtime.consider("climate", context, options, targets, _NOW + timedelta(hours=4), _NOW) is None
    assert runtime.status == "ai_no_eligible_inputs"
    spawn.assert_not_called()
    plan, _ = project(DryRunPlanner(options), context, None, status=runtime.status)
    assert not plan.actions


def test_estimated_power_preconditions_locally_with_negative_export_price() -> None:
    context, options = powercalc_afternoon(_NOW)
    assert _ai_request_targets(context, options) == {"export_limit": "export"}
    plan, projected = project(DryRunPlanner(options), context, _decode(_reply()), status="ai_accepted", revision=5)
    assert len(plan.actions) == 1, plan.device_plans["climate"]["preconditioning"]
    action = plan.actions[0]
    assert action.asset == ActionAsset.DAIKIN
    assert action.desired_state["hvac_mode"] == "cool"
    assert action.desired_state["target_temperature"] == 19
    assert action.desired_state[AI_END] == (_NOW + timedelta(minutes=90)).isoformat()
    assert action.desired_state[AI_WINDOW] == action.execute_not_before.isoformat()
    assert action.expected_cost_delta is None
    assert projected.slots[0].projected_hvac_load_kw >= 4.64
    assert projected.export_limit["scheduled_blocks"] == []
    assert plan.decision_audit["ai_revision"] == 5
    assert plan.device_plans["climate"]["preconditioning"]["planning_source"] == "local_tariff"


@pytest.mark.parametrize("case", ["manual", "flat", "grid", "dwell", "owned", "measured", "observe", "waiting"])
def test_estimated_climate_does_not_override_local_guards_or_break_export(case) -> None:
    context, options = powercalc_afternoon(_NOW)
    if case == "manual":
        context.active_overrides = [Override("manual_hvac", "user", None, "manual")]
    if case == "flat":
        for slot in context.slots:
            slot.import_price = 0.045
    if case == "grid":
        options["grid_import_limit_kw"] = 3
    if case == "dwell":
        options["hvac_min_cycle_minutes"] = 100
    if case == "measured":
        context.climate_inputs["power_source_type"] = "measured"
    if case == "observe":
        options["hvac_decision_policy"] = "observe"
    plan, _ = project(
        DryRunPlanner(options),
        context,
        None if case == "waiting" else _decode(_reply()),
        status="ai_accepted",
        active_ends={"climate": _NOW + timedelta(minutes=10)} if case == "owned" else {},
        revision=5,
    )
    assert not plan.actions
    if case == "grid":
        assert plan.device_plans["climate"]["preconditioning"]["reason"] == "grid_import_limit_exceeded"
    if case != "waiting":
        assert plan.control_area_health[ActionAsset.ENPHASE_EXPORT_LIMIT]["ready"]


def _configure_rooms(context, options, *, bed: int, require_both: bool) -> None:
    from test_zone_control import room_context

    rooms = room_context(main=23, bed=bed)
    for room in rooms.climate_inputs["zones"].values():
        room["temperature_source"]["updated_at"] = _NOW.isoformat()
    options["hvac_precondition_configured_zones_only"] = True
    context.climate_inputs = rooms.climate_inputs
    context.climate_zone_entities = rooms.climate_zone_entities
    if require_both:
        context.climate_inputs["zone_topology"]["safe_open_sets"] = [["switch.main", "switch.bed"]]


@pytest.mark.parametrize(
    "case",
    ["tariff", "price_rise", "no_slots", "source", "target", "room_complete", "airflow_blocked", "expired"],
)
def test_estimated_climate_rechecks_owned_window(tmp_path, case) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-local")
        context, options = powercalc_afternoon(_NOW)
        if case in {"room_complete", "airflow_blocked"}:
            _configure_rooms(context, options, bed=22, require_both=case == "airflow_blocked")
        planner = DryRunPlanner(options)
        plan, _ = project(planner, context, _decode(_reply()), status="ai_accepted")
        assert plan.actions, plan.device_plans["climate"]["preconditioning"]
        action = plan.actions[0]
        context.hvac_control = dict(action.desired_state)
        await store.async_save_ownership({"hvac_control": {"phase": "preconditioning"}})
        restore = AsyncMock()
        executor = SimpleNamespace(store=store, options=planner.options, async_restore_device_control=restore)
        assert await async_reserve_end(executor, action, _NOW)
        await async_finish_ends(executor, _NOW + timedelta(minutes=1), context)
        restore.assert_not_called()
        context.current_hvac_power_kw = 0
        ownership = store.data["ownership"]
        held, retained = project(
            planner,
            context,
            _decode(_reply()),
            status="ai_accepted",
            active_ends=active_ends(ownership),
            active_windows=control_windows(ownership),
        )
        assert retained.slots[0].projected_hvac_load_kw >= 4.64
        assert "remains reserved" in held.decision_audit["ai_rationale"]
        if case == "expired":
            context.climate_inputs["import_interval"] = {
                "start_time": _NOW.isoformat(),
                "end_time": (_NOW + timedelta(minutes=2)).isoformat(),
            }
            boundary = _NOW + timedelta(minutes=2)
            ownership["ai_control_ends"][ActionAsset.ENPHASE_EXPORT_LIMIT] = {"end": boundary.isoformat()}
            await async_finish_ends(executor, boundary, context, due_only=True)
            restore.assert_not_called()
            assert active_ends(store.data["ownership"]) == {"climate": _NOW + timedelta(minutes=90)}
            # Planning began before the boundary. Keep the expired first
            # slot in the original snapshot to exercise dispatch-time alignment.
            context.slots[0].end_at = boundary
            context.slots[1].valid_at = boundary
            context.slots[1].end_at = context.slots[2].valid_at
            context.climate_inputs["tariff_intervals"] = [
                {
                    "start": boundary.isoformat(),
                    "end": (boundary + timedelta(minutes=30)).isoformat(),
                    "price": context.slots[0].import_price,
                }
            ]
            context.hvac_tariff_slots = powercalc_afternoon(_NOW)[0].slots
            await async_finish_ends(executor, boundary, context)
            restore.assert_not_called()
            assert context.created_at == _NOW and context.slots[0].valid_at == _NOW
            waiting, _ = project(
                planner,
                context,
                None,
                status="ai_waiting",
                active_ends=active_ends(ownership),
                active_windows=control_windows(ownership),
            )
            assert "remains reserved" in waiting.decision_audit["ai_rationale"]
            assert "Waiting" in waiting.summary
            context.climate_inputs["tariff_intervals"].clear()
            await async_finish_ends(executor, boundary, context)
            restore.assert_awaited_once_with(ActionAsset.DAIKIN, "import_interval_pending")
            await hass.async_stop(force=True)
            return
        if case in {"tariff", "price_rise"}:
            for slot in context.slots:
                slot.import_price = 0.045 if case == "tariff" else 0.34
        elif case == "no_slots":
            context.slots.clear()
        elif case == "source":
            context.climate_inputs.clear()
        elif case in {"room_complete", "airflow_blocked"}:
            assert action.desired_state["zone_power"] == {"switch.main": "on", "switch.bed": "on"}
            context.climate_inputs["zones"]["switch.bed"]["temperature"] = 19
            updated = planner.hvac_policy.tariff_preparation(deepcopy(context))
            assert updated is not None
            if case == "room_complete":
                assert updated.desired_state["zone_power"]["switch.bed"] == "off"
            else:
                assert updated.desired_state["zone_control_blocked"] == "minimum_airflow_unproven"
        else:
            context.current_hvac_temperature_c = 19
        await async_finish_ends(executor, _NOW + timedelta(minutes=2), context)
        restore.assert_awaited_once_with(ActionAsset.DAIKIN, "ai_control_window_ended")
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize("blocked", [False, True])
def test_joint_preparation_retains_requested_transition_to_zero_export(blocked) -> None:
    context, options = powercalc_afternoon(_NOW)
    if blocked:
        _configure_rooms(context, options, bed=19, require_both=True)
    end = (_NOW + timedelta(minutes=30)).isoformat()
    context.export_limit.update(
        feedback={"watts": None},
        blocks=[
            {
                "start": _NOW.isoformat(),
                "end": end,
                "watts": 0,
                "price": -0.017,
                "confidence": 1,
            }
        ],
    )
    row = {"operation": "export_limit", "target": "export", "setting": "zero", "start": _NOW.isoformat(), "end": end}
    schedule = decode_schedule(
        _reply(row), targets=_ai_request_targets(context, options), start=_NOW, end=_NOW + timedelta(hours=4)
    )
    plan, projected = project(DryRunPlanner(options), context, schedule, status="ai_accepted")
    expected = {ActionKind.SET_EXPORT_LIMIT}
    if blocked:
        preparation = plan.device_plans["climate"]["preconditioning"]
        assert preparation["status"] == "blocked"
        assert preparation["reason"] == "minimum_airflow_unproven"
    else:
        expected.add(ActionKind.SET_HVAC)
        assert "Local tariff" in plan.decision_audit["ai_rationale"]
        assert "export limit" in plan.decision_audit["ai_rationale"]
        assert "vehicle readiness" not in plan.decision_audit["ai_rationale"]
        joint, _ = project(
            DryRunPlanner(options), context, replace(schedule, rationale="lower_cost"), status="ai_accepted"
        )
        assert "lower energy cost" in joint.decision_audit["ai_rationale"]
        assert "Local tariff" in joint.decision_audit["ai_rationale"]
    assert {action.kind for action in plan.actions} == expected
    deadlines = {action.kind: action.desired_state[AI_END] for action in plan.actions}
    assert deadlines[ActionKind.SET_EXPORT_LIMIT] == end
    if not blocked:
        assert deadlines[ActionKind.SET_HVAC] == (_NOW + timedelta(minutes=90)).isoformat()
    assert projected.export_limit["scheduled_blocks"][0]["watts"] == 0
    assert plan.preview[0]["assumed_zero_export"] is True


def test_zero_export_hold_requires_settled_negative_windows_and_no_other_control() -> None:
    context = _context()
    targets = {"export_limit": "export"}
    context.export_limit = {
        "feedback_ready": True,
        "feedback": {"watts": 0},
        "blocks": [{"watts": 0, "price": -0.03}],
    }
    assert _confirmed_export_hold(context, targets, {})
    assert not _confirmed_export_hold(context, targets, {"export": {"end": _NOW}})
    assert not _confirmed_export_hold(context, {**targets, "cool": "climate"}, {})
    context.export_limit["blocks"].append({"watts": None, "price": 0.01})
    assert not _confirmed_export_hold(context, targets, {})


def test_ai_request_excludes_unvalidated_climate_without_losing_export() -> None:
    context, options, _, _ = mixed_site_snapshot(_NOW)
    assert "heat" in permitted_targets(context, options)
    targets = _ai_request_targets(context, options)
    assert targets["export_limit"] == "export"
    assert "climate" not in targets.values()
    context.climate_engine["modes"] = {
        "heat": {"ready": True, "blockers": ["power_provenance_not_measured"]},
        "cool": {"ready": False},
    }
    assert _ai_request_targets(context, options) == targets
    context.climate_engine["modes"]["heat"]["blockers"] = []
    assert _ai_request_targets(context, options) == {**targets, "heat": "climate"}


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
            DryRunPlanner({**options, CONF_GRID_IMPORT_LIMIT_KW: 8.5}),
            context,
            without_climate,
            status="ai_accepted",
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
        DryRunPlanner(_OPTIONS),
        context,
        _decode(_reply()),
        status="ai_accepted",
        active_ends={"vehicle": end},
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
        "ev_power_entity": "sensor.power",
        "ev_soc_entity": "sensor.soc",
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


@pytest.mark.parametrize(
    "source",
    [
        CONF_HOUSEHOLD_LOAD,
        CONF_DAIKIN_POWER,
        CONF_PV_FORECAST,
        "weather_entity",
        "shared",
    ],
)
def test_measurement_changes_request_but_allows_fresh_projection(source) -> None:
    meter = SimpleNamespace(state="600", attributes={"unit_of_measurement": "W"})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: meter))
    mapping = {source: "sensor.load"}
    if source == "shared":
        mapping = dict.fromkeys((CONF_HOUSEHOLD_LOAD, CONF_PV_FORECAST), "sensor.load")

    def identities():
        readings = {}
        projection = _decision_input_fingerprint(
            hass,
            mapping,
            _OPTIONS,
            [],
            now=_NOW,
            include_time_bucket=False,
            refreshable_readings=readings,
        )
        return projection, readings

    previous, before = identities()
    if source == "weather_entity":
        meter.attributes["temperature"] = 21
    else:
        meter.state = "830"
    current, after = identities()
    assert previous == current
    assert before["sensor.load"] != after["sensor.load"]
    meter.state = "unavailable"
    assert identities()[0] != current
    if source == CONF_DAIKIN_POWER:
        meter.state = "invalid"
        assert identities()[0] != current


def _make_sensor_fingerprint_probe(*roles, tariff_issues=None, track_changes=True):
    sensor = "sensor.sun"
    mapping = dict.fromkeys(roles, sensor)
    reading = SimpleNamespace(
        state="210",
        attributes={
            "unit_of_measurement": "W/m²",
            "issued_at": _NOW.isoformat(),
            "forecast": [{"valid_at": _NOW.isoformat(), "irradiance": 200}],
        },
    )
    hass = SimpleNamespace(states={sensor: reading})

    anchors = {} if track_changes else None

    def fingerprint():
        return _decision_input_fingerprint(
            hass,
            mapping,
            _OPTIONS,
            [],
            now=_NOW,
            include_time_bucket=False,
            refreshable_readings={},
            tariff_fingerprint_issues=tariff_issues,
            ai_material_values=anchors,
        )

    return reading, fingerprint


@pytest.mark.parametrize("roles", [(), (CONF_PV_FORECAST,)])
def test_irradiance_refresh_preserves_strict_evidence(roles) -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE, CONF_HVAC_IRRADIANCE_FORECAST, *roles)
    original = fingerprint()
    reading.state = "180"
    assert fingerprint() == original
    for invalid in ("-1", "nan", "inf"):
        reading.state = invalid
        assert fingerprint() != original
    reading.state = "180"
    assert fingerprint() == original
    reading.attributes["unit_of_measurement"] = "W/m2"
    assert fingerprint() != original


@pytest.mark.parametrize("roles", [(), (CONF_PV_FORECAST,), ("ev_power_entity",), (CONF_AMBER_IMPORT_PRICE,)])
def test_irradiance_forecast_stays_strict_across_shared_mappings(roles) -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE_FORECAST, *roles)
    original = fingerprint()
    reading.attributes["issued_at"] = (_NOW - timedelta(days=1)).isoformat()
    assert fingerprint() != original
    reading.attributes["issued_at"] = _NOW.isoformat()
    assert fingerprint() == original
    reading.attributes["forecast"][0]["irradiance"] = 150
    assert fingerprint() != original


@pytest.mark.parametrize("meter", [CONF_DAIKIN_POWER, CONF_HOUSEHOLD_LOAD])
def test_meter_change_can_revalidate_with_a_shared_irradiance_forecast(meter) -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE_FORECAST, meter)
    reading.attributes["unit_of_measurement"] = "W"
    original = fingerprint()
    reading.state = "700"
    assert fingerprint() == original
    reading.attributes["issued_at"] = (_NOW - timedelta(days=1)).isoformat()
    assert fingerprint() != original


@pytest.mark.parametrize("role", [CONF_HVAC_IRRADIANCE_FORECAST, CONF_DAIKIN_POWER, CONF_HOUSEHOLD_LOAD])
def test_ev_meter_telemetry_preserves_shared_measurement_identity(role) -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(role, "ev_power_entity")
    original = fingerprint()
    reading.state = "510"
    assert fingerprint() == original
    reading.state = "unavailable"
    assert fingerprint() != original


def test_weather_temperature_and_irradiance_forecast_have_independent_identity() -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE_FORECAST, "weather_entity")
    reading.state = "sunny"
    reading.attributes["temperature"] = 20
    original = fingerprint()
    reading.attributes["temperature"] = 22
    assert fingerprint() == original
    reading.attributes["forecast"][0]["irradiance"] = 210
    assert fingerprint() != original


@pytest.mark.parametrize(
    "roles",
    [
        (),
        (CONF_PV_FORECAST,),
        (CONF_HOUSEHOLD_LOAD,),
        (CONF_DAIKIN_POWER,),
        ("ev_power_entity",),
        ("ev_energy_entity",),
        ("ev_power_entity", CONF_PV_FORECAST),
        (CONF_AMBER_IMPORT_PRICE,),
        (CONF_AMBER_EXPORT_PRICE,),
    ],
)
@pytest.mark.parametrize("solar_roles", [(), (CONF_HVAC_IRRADIANCE,), (CONF_HVAC_IRRADIANCE_FORECAST,)])
def test_irradiance_refresh_keeps_shared_control_target_strict(roles, solar_roles) -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe("climate_target_high_entity", *roles, *solar_roles)
    reading.state = "21"
    original = fingerprint()
    reading.state = "22"
    assert fingerprint() != original


def test_tariff_cannot_hide_a_shared_irradiance_measurement() -> None:
    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE, CONF_AMBER_IMPORT_PRICE)
    original = fingerprint()
    reading.state = "unavailable"
    assert fingerprint() != original


def test_incomplete_tariff_fingerprint_retains_shared_irradiance_forecast() -> None:
    issues = {}
    reading, fingerprint = _make_sensor_fingerprint_probe(
        CONF_HVAC_IRRADIANCE_FORECAST,
        CONF_AMBER_IMPORT_PRICE,
        tariff_issues=issues,
    )
    reading.attributes["detailedForecast"] = [{"per_kwh": "9" * 257}]
    original = fingerprint()
    assert "sensor.sun" in issues
    reading.attributes["forecast"][0]["irradiance"] = 180
    assert fingerprint() != original


def test_shared_irradiance_forecast_compares_named_fields_in_wide_rows() -> None:
    from custom_components.ha_energy_planner.forecasts import MAX_FORECAST_SOURCE_ROWS

    reading, fingerprint = _make_sensor_fingerprint_probe(CONF_HVAC_IRRADIANCE_FORECAST, CONF_PV_FORECAST)
    row = {str(index): 0 for index in range(MAX_FORECAST_SOURCE_ROWS)}
    row.update(valid_at=_NOW.isoformat(), irradiance=200)
    reading.attributes["forecast"] = [row]
    original = fingerprint()
    row["irradiance"] = 180
    assert fingerprint() != original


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


@pytest.mark.parametrize("key", ["battery_soc_entity", "ev_soc_entity", "hvac_humidity_entity", "weather_entity"])
def test_restored_sensor_cannot_revalidate_live_schedule(key):
    reading, fingerprint = _make_sensor_fingerprint_probe(key, track_changes=False)
    reading.state = "sunny" if key == "weather_entity" else "42"
    reading.attributes = {"unit_of_measurement": "%"}
    live = fingerprint()
    reading.attributes["restored"] = True
    assert fingerprint() != live


def test_battery_telemetry_below_material_threshold_preserves_request_identity() -> None:
    battery = SimpleNamespace(state="50.00", attributes={})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: battery))
    values = {}

    def fingerprint():
        return _decision_input_fingerprint(
            hass,
            {CONF_BATTERY_SOC: "sensor.battery"},
            _OPTIONS,
            [],
            now=_NOW,
            include_time_bucket=False,
            ai_material_values=values,
        )

    original = fingerprint()
    battery.state = "50.01"
    assert fingerprint() == original
    battery.state = "47.00"
    assert fingerprint() != original
    battery.state = "3.11"
    boundary = fingerprint()
    battery.state = "3.2655"  # Exactly 5%, also material to the event listener.
    assert fingerprint() != boundary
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
        planner,
        context,
        renewed,
        status="ai_response_ready",
        active_ends={"vehicle": prior},
        active_windows=windows,
        new_response=True,
    )
    assert updated.actions[0].desired_state[AI_CONTINUATION] == prior.isoformat()
    assert updated.device_plans["ev"]["ai_readiness"]["projected_soc_percent"] == pytest.approx(51.667)
    context.ev_session_generation = 2
    with pytest.raises(ScheduleError, match="ai_control_window_reserved"):
        project(
            planner,
            context,
            renewed,
            status="ai_response_ready",
            active_ends={"vehicle": prior},
            active_windows=windows,
            new_response=True,
        )


@pytest.mark.parametrize("fallback", [{"fallback_applied": True}, {"recovery_pending": True}])
def test_ai_ev_waits_for_usable_load_evidence(fallback) -> None:
    context = _context()
    context.input_health = InputHealth.DEGRADED
    context.ev_evidence["load_fallback"] = fallback
    assert permitted_targets(context, _OPTIONS) == {}


@pytest.mark.parametrize(("gap_seconds", "both_negative"), [(300, False), (600, False), (1200, False), (300, True)])
def test_ai_export_intervals_respect_release_gap(gap_seconds: int, both_negative: bool) -> None:
    context = _context()
    middle = _NOW + timedelta(minutes=30)
    end = middle + timedelta(minutes=30)
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": 0},
        "blocks": [
            {"start": _NOW.isoformat(), "end": middle.isoformat(), "watts": None, "price": 0.01, "confidence": 1},
            {"start": middle.isoformat(), "end": end.isoformat(), "watts": 0, "price": -0.01, "confidence": 1},
        ],
    }
    if both_negative:
        context.export_limit["feedback"]["watts"] = None
        context.export_limit["blocks"][0].update(watts=0, price=-0.03)
    options = {
        **_OPTIONS,
        CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True,
        CONF_COMMAND_RATE_LIMIT_SECONDS: gap_seconds,
    }
    targets = {"export_limit": "export"}
    data = request_snapshot(instructions(context, options, targets))
    assert data["export_min_gap_seconds"] == gap_seconds
    rows = [
        {"operation": "export_limit", "target": "export", "setting": setting, "start": start, "end": stop}
        for start, stop, setting in data["export_intervals"]
    ]
    assert len(rows) == 2
    if gap_seconds == 1200:
        assert rows[1]["start"] == middle.isoformat()
        rows = rows[1:]
    schedule = decode_schedule(_reply(*rows), targets=targets, start=_NOW, end=end)
    plan, _ = project(DryRunPlanner(options), context, schedule, status="ai_accepted", new_response=True)
    assert len(plan.actions) == len(rows)
    if both_negative:
        first, second = plan.actions
        assert first.desired_state[AI_END] == middle.isoformat()
        assert second.execute_not_before == middle + timedelta(seconds=gap_seconds)
        assert first.desired_state["watts"] == second.desired_state["watts"] == 0


@pytest.mark.parametrize(("watts", "setting"), [(0, "zero"), (None, "disabled"), (1000, None)])
def test_export_request_omits_redundant_confirmed_settings(watts, setting) -> None:
    context = _context()
    context.export_limit = {
        "feedback_ready": True,
        "feedback": {"watts": watts},
        "blocks": [{"start": _NOW.isoformat(), "end": _action()["end"], "watts": watts if setting else 0}],
    }
    data = request_snapshot(instructions(context, _OPTIONS, {"export_limit": "export"}))
    assert data["export_confirmed_setting"] == setting
    assert bool(data["export_intervals"]) == (setting is None)


def test_confirmed_disabled_does_not_delay_zero_export_at_negative_boundary() -> None:
    context = _context()
    middle = _NOW + timedelta(minutes=30)
    end = middle + timedelta(minutes=30)
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": None},
        "blocks": [
            {"start": _NOW.isoformat(), "end": middle.isoformat(), "watts": None, "price": 0.01},
            {"start": middle.isoformat(), "end": end.isoformat(), "watts": 0, "price": -0.01},
        ],
    }
    data = request_snapshot(instructions(context, _OPTIONS, {"export_limit": "export"}))
    assert data["export_intervals"] == [[middle.isoformat(), end.isoformat(), "zero"]]


def test_export_request_leaves_a_gap_after_the_owned_window() -> None:
    context = _context()
    release = _NOW + timedelta(minutes=12)
    end = release + timedelta(minutes=30)
    context.ev_evidence["ai_owned_until"] = {"export": release.isoformat()}
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": None},
        "blocks": [
            {"start": _NOW.isoformat(), "end": release.isoformat(), "watts": None, "price": 0.01, "confidence": 1},
            {"start": release.isoformat(), "end": end.isoformat(), "watts": 0, "price": -0.01, "confidence": 1},
        ],
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True}
    targets = {"export_limit": "export"}
    data = request_snapshot(instructions(context, options, targets))
    ((start, stop, setting),) = data["export_intervals"]
    assert start == (release + timedelta(minutes=5)).isoformat()
    row = {"operation": "export_limit", "target": "export", "setting": setting, "start": start, "end": stop}
    schedule = decode_schedule(_reply(row), targets=targets, start=_NOW, end=end)
    plan, _ = project(
        DryRunPlanner(options),
        context,
        schedule,
        status="ai_accepted",
        active_ends={"export": release},
        new_response=True,
    )
    assert len(plan.actions) == 1


def test_export_only_writes_are_bound_to_proposed_tariff_window() -> None:
    context = _context()
    context.input_health = InputHealth.UNSAFE
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": None},
        "blocks": [
            {
                "start": _NOW.isoformat(),
                "end": (_NOW + timedelta(minutes=30)).isoformat(),
                "watts": 0,
                "price": -0.1,
                "confidence": 1,
            }
        ],
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True}
    start = (_NOW + timedelta(minutes=5)).isoformat()
    row = {
        "operation": "export_limit",
        "target": "export",
        "setting": "zero",
        "start": start,
        "end": (_NOW + timedelta(minutes=20)).isoformat(),
    }
    schedule = decode_schedule(
        _reply(row), targets={"export_limit": "export"}, start=_NOW, end=_NOW + timedelta(hours=1)
    )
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
        project(
            DryRunPlanner(options),
            context,
            replace(
                schedule,
                actions=(replace(schedule.actions[0], setting="disabled"),),
            ),
            status="ai_accepted",
        )
    with pytest.raises(ScheduleError, match="ai_export_cooldown"):
        project(
            DryRunPlanner(options),
            context,
            replace(
                schedule,
                actions=(replace(schedule.actions[0], end=_NOW + timedelta(minutes=8)),),
            ),
            status="ai_accepted",
        )
    action = plan.actions[0]
    assert acquisition_rejection(action, action.execute_not_before, options) is None
    assert acquisition_rejection(action, action.execute_not_before + timedelta(seconds=1), options) == "ai_action_dwell"
    with pytest.raises(ScheduleError, match="ai_export_cooldown"):
        project(DryRunPlanner({**options, "command_rate_limit_seconds": 1200}), context, schedule, status="ai_accepted")


def test_export_only_cap_removal_requires_safe_unrestricted_export() -> None:
    context = _context()
    context.input_health = InputHealth.UNSAFE
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": 0},
        "blocks": [
            {
                "start": _NOW.isoformat(),
                "end": (_NOW + timedelta(minutes=30)).isoformat(),
                "watts": None,
                "price": 0.1,
                "confidence": 1,
            }
        ],
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True, CONF_GRID_EXPORT_LIMIT_KW: 2}
    row = {
        "operation": "export_limit",
        "target": "export",
        "setting": "disabled",
        "start": (_NOW + timedelta(minutes=5)).isoformat(),
        "end": (_NOW + timedelta(minutes=25)).isoformat(),
    }
    schedule = decode_schedule(
        _reply(row), targets={"export_limit": "export"}, start=_NOW, end=_NOW + timedelta(hours=1)
    )
    assert project(DryRunPlanner(options), context, schedule, status="ai_accepted")[0].actions
    context.slots[1].pv_forecast_kw = 6
    with pytest.raises(ScheduleError, match="grid_export_limit_exceeded"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_export_projection_restores_the_saved_baseline_at_the_owned_end() -> None:
    context = _context()
    context.export_limit = {
        "feedback_ready": True,
        "feedback": {"watts": 0},
        "ownership": {"baseline": {"watts": None}},
    }
    end = _NOW + timedelta(minutes=5)
    plan, _ = project(
        DryRunPlanner(_OPTIONS),
        context,
        _decode(_reply()),
        status="ai_accepted",
        active_ends={"export": end},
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
    schedule = decode_schedule(
        _reply(
            {
                "operation": "battery_profile",
                "target": "battery",
                "setting": "arbitrage",
                "start": _action()["start"],
                "end": _action()["end"],
            }
        ),
        targets={"battery_profile": "battery"},
        start=_NOW,
        end=_NOW + timedelta(hours=1),
    )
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
    schedule = decode_schedule(
        _reply(
            {
                "operation": "battery_profile",
                "target": "battery",
                "setting": "arbitrage",
                "start": _action()["start"],
                "end": _action()["end"],
            }
        ),
        targets={"battery_profile": "battery"},
        start=_NOW,
        end=_NOW + timedelta(hours=1),
    )
    assert project(DryRunPlanner(options), context, schedule, status="ai_accepted")[0].actions
    context.ev_evidence["ai_other_ev_kw"] = 4
    with pytest.raises(ScheduleError, match="ai_battery_takeover_unproven"):
        project(DryRunPlanner(options), context, schedule, status="ai_accepted")


def test_climate_uses_an_independent_trajectory_for_the_selected_window(monkeypatch) -> None:
    context = _context()
    context.current_hvac_mode = "cool"
    context.current_hvac_temperature_c = 23
    context.current_outdoor_temperature_c = 30
    for slot in context.slots:
        slot.outdoor_temperature_forecast_c = 32
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 26
    options = {**_OPTIONS, CONF_CLIMATE_CONTROL_ENABLED: True}
    schedule = decode_schedule(
        _reply(
            {
                "operation": "cool",
                "target": "climate",
                "temperature_c": 22,
                "start": _action()["start"],
                "end": _action()["end"],
            }
        ),
        targets={"cool": "climate"},
        start=_NOW,
        end=_NOW + timedelta(hours=1),
    )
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
            "zones": {
                main: {
                    "temperature": 22,
                    "temperature_entity": "sensor.main",
                    "low": 22,
                    "high": 25,
                    "temperature_source": {"fresh": True},
                    "cooling_equipment_offset_c": -1,
                }
            },
        }
        trajectory = ClimateTrajectory((23.0,) * 12, (1.0,) * 12, zones={main: (26.0,) * 12})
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
        project(
            DryRunPlanner(options),
            context,
            schedule,
            status="ai_accepted",
            active_ends={"climate": _NOW + timedelta(minutes=20)},
            active_windows={
                "climate": {
                    "start": (_NOW - timedelta(minutes=150)).isoformat(),
                    "intent": {"hvac_mode": "cool", "target_temperature": 22},
                }
            },
        )
    with pytest.raises(ScheduleError, match="ai_hvac_maximum_lead"):
        project(
            DryRunPlanner({**options, "hvac_precondition_max_lead_minutes": 25, "hvac_precondition_lead_minutes": 20}),
            context,
            schedule,
            status="ai_accepted",
        )
    context.hvac_control = {"released_until": (_NOW + timedelta(minutes=10)).isoformat()}
    with pytest.raises(ScheduleError, match="ai_hvac_release_hold"):
        project(
            DryRunPlanner(options),
            context,
            schedule,
            status="ai_accepted",
            active_ends={"climate": _NOW + timedelta(minutes=20)},
            active_windows={
                "climate": {"start": _NOW.isoformat(), "intent": {"hvac_mode": "cool", "target_temperature": 22}}
            },
        )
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
    action = replace(
        plan.actions[0],
        asset=ActionAsset.ENPHASE_EXPORT_LIMIT,
        desired_state={**plan.actions[0].desired_state, "tariff_block": block},
    )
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
        runtime.consider("ready", _context(), _OPTIONS, _TARGETS, end, _NOW, evidence=AIEvidence(evidence_end))
        await runtime._task
        assert runtime.decision.expires == evidence_end
        assert await runtime.async_wait_for_response()
        clock[0] = evidence_end
        assert not await runtime.async_wait_for_response()

    asyncio.run(run())


def test_ai_evidence_deadline_combines_tariffs_forecasts_and_recovery_by_area() -> None:
    def state(age: int):
        return SimpleNamespace(state="1", attributes={"unit": "W"}, last_updated=_NOW - timedelta(minutes=age))

    sensors = {
        "sensor.import": state(11),
        "sensor.export": state(10),
        "sensor.pv": state(112),
        "sensor.load": state(103),
    }
    issued_at = (_NOW - timedelta(minutes=24)).isoformat()
    manager = InputManager(
        SimpleNamespace(states=sensors),
        {
            CONF_AMBER_IMPORT_PRICE: "sensor.import",
            CONF_AMBER_EXPORT_PRICE: "sensor.export",
            CONF_PV_FORECAST: "sensor.pv",
            CONF_HOUSEHOLD_LOAD: "sensor.load",
        },
        _OPTIONS,
    )
    manager._tariff_inputs = {
        "sensor.import": (sensors["sensor.import"], _TariffInput({})),
        "sensor.export": (sensors["sensor.export"], _TariffInput({"issued_at": issued_at})),
    }
    context = _context()
    assert manager.ai_evidence(context, {}).fixed_until is None
    assert manager.ai_evidence(context, {"export_limit": "export"}).fixed_until == _NOW + timedelta(minutes=6)
    assert manager.ai_evidence(context, {"charge_ev": "vehicle"}).fixed_until == _NOW + timedelta(minutes=8)

    manager.load_forecast_details = {"fallback_applied": True}
    manager._fallback_until = _NOW + timedelta(minutes=4)
    assert manager.ai_evidence(context, {"charge_ev": "vehicle"}).fixed_until == _NOW + timedelta(minutes=4)
    context.weather_evidence["grace_expires_at"] = (_NOW + timedelta(minutes=3)).isoformat()
    assert manager.ai_evidence(context, {"heat": "climate"}).fixed_until == _NOW + timedelta(minutes=3)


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
    manager = InputManager(
        SimpleNamespace(states={}),
        {
            **({CONF_AMBER_EXPORT_PRICE: entity} if export_sample != "unmapped" else {}),
            CONF_AMBER_IMPORT_PRICE: "sensor.import",
        },
        _OPTIONS,
    )
    if export_sample in {"empty", "unusable"}:
        state = SimpleNamespace(last_updated=_NOW) if export_sample == "unusable" else None
        manager._tariff_inputs[entity] = (state, _TariffInput({"issued_at": "bad date"}))
    assert manager.ai_evidence(_context(), {"export_limit": "export"}).fixed_until is None
    regular_deadline = _NOW + timedelta(minutes=_OPTIONS[CONF_PRICE_FRESHNESS_MINUTES])
    assert manager.ai_evidence(_context(), {"charge_ev": "vehicle"}).fixed_until == (
        regular_deadline if export_sample == "unusable" else None
    )


@pytest.mark.parametrize("weather_grace", [None, "bogus", "2026-12-11T00:01:00"])
def test_missing_fallback_deadline_fails_closed(weather_grace) -> None:
    load = SimpleNamespace(state="1250", attributes={"unit": "W"}, last_updated=_NOW - timedelta(days=1))
    manager = InputManager(
        SimpleNamespace(states={"sensor.load": load}),
        {
            CONF_HOUSEHOLD_LOAD: "sensor.load",
        },
        _OPTIONS,
    )
    manager.load_forecast_details = {"fallback_applied": True}
    context = _context()
    context.weather_evidence["grace_expires_at"] = weather_grace
    assert manager.ai_evidence(context, {"heat": "climate"}).fixed_until == context.created_at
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
        assert runtime.wake_at(_NOW) == _NOW + timedelta(minutes=15)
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


def test_failed_ai_snapshot_does_not_consume_a_request_interval(monkeypatch):
    async def run():
        provider = AsyncMock(return_value=_decode(_reply()))
        runtime = _provider_runtime(monkeypatch, provider)
        args = ("steady", _context(), _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW)
        with monkeypatch.context() as failure:
            failure.setattr(ai_runtime, "deepcopy", Mock(side_effect=ValueError("snapshot unavailable")))
            with pytest.raises(ValueError, match="snapshot unavailable"):
                runtime.consider(*args)
        runtime.consider(*args)
        assert await runtime.async_wait_for_response()
        provider.assert_awaited_once()

    asyncio.run(run())


def test_ai_request_snapshot_is_detached_and_only_copied_after_admission(monkeypatch):
    async def run():
        provider = AsyncMock(return_value=_decode(_reply()))
        runtime = _provider_runtime(monkeypatch, provider)
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: 0)
        captured = Mock(side_effect=deepcopy)
        monkeypatch.setattr(ai_runtime, "deepcopy", captured)
        context = _context()
        context.climate_engine = {"observations": [{"temperature": 21}]}
        end = _NOW + timedelta(hours=1)

        runtime.consider("steady", context, _OPTIONS, _TARGETS, end, _NOW)
        runtime.consider("steady", context, _OPTIONS, _TARGETS, end, _NOW)
        captured.assert_called_once_with(context)
        context.climate_engine["observations"][0]["temperature"] = 22
        assert await runtime.async_wait_for_response()
        request_context = provider.await_args.args[2]
        assert request_context.climate_engine["observations"][0]["temperature"] == 21

        runtime.consider("steady", context, _OPTIONS, _TARGETS, end, _NOW)
        captured.assert_called_once()
        provider.assert_awaited_once()

    asyncio.run(run())


def _provider_runtime(monkeypatch, provider, now=lambda: _NOW):
    monkeypatch.setattr(ai_runtime.dt_util, "utcnow", now)
    monkeypatch.setattr(ai_runtime, "async_request_schedule", provider)
    return ai_runtime.AIPlanningRuntime(None, asyncio.create_task, Mock())


def _timed_provider_runtime(
    monkeypatch,
    elapsed_seconds: Callable[[], int],
    *,
    replies=None,
) -> tuple[ai_runtime.AIPlanningRuntime, Callable[[], datetime], AsyncMock]:
    """Advance the request timer and authority clock together."""
    provider = AsyncMock(return_value=_decode(_reply()), side_effect=replies)
    monkeypatch.setattr(ai_runtime, "monotonic", elapsed_seconds)

    def now():
        return _NOW + timedelta(seconds=elapsed_seconds())

    return _provider_runtime(monkeypatch, provider, now), now, provider


async def _publish_initial_response(runtime: ai_runtime.AIPlanningRuntime) -> ai_runtime.Decision:
    assert await runtime.async_wait_for_response()
    original = runtime.decision
    assert original is not None
    runtime.accepted(original.revision)
    return original


class _MarketRevalidation(NamedTuple):
    runtime: ai_runtime.AIPlanningRuntime
    candidate: ai_runtime.Decision
    consider: Callable[..., ai_runtime.Decision | None]


def _consider_market(runtime, identity, *, options, now):
    return runtime.consider(
        identity,
        _context(),
        options,
        _TARGETS,
        _NOW + timedelta(hours=1),
        now,
        projection_identity="same",
    )


async def _start_market_revalidation(monkeypatch, replacement) -> _MarketRevalidation:
    """Start a replacement request while checking a published schedule locally."""
    provider = AsyncMock(side_effect=[_decode(_reply()), replacement])
    runtime = _provider_runtime(monkeypatch, provider)
    clock = Mock(return_value=0)
    monkeypatch.setattr(ai_runtime, "monotonic", clock)

    def consider(identity, *, advance_monotonic_minutes=0):
        clock.return_value += advance_monotonic_minutes * 60
        return _consider_market(runtime, identity, options=_OPTIONS, now=_NOW)

    consider("initial")
    original = await _publish_initial_response(runtime)
    candidate = consider("changed", advance_monotonic_minutes=_OPTIONS[CONF_AI_PLANNING_REFRESH_INTERVAL])
    assert candidate.expires == original.expires
    assert runtime.pending
    return _MarketRevalidation(runtime, candidate, consider)


def test_expiry_between_interruption_and_retry_retires_the_draft(monkeypatch) -> None:
    async def run():
        check = await _start_market_revalidation(monkeypatch, _decode(_reply()))
        runtime = check.runtime
        assert runtime.revalidation_pending
        expires = check.candidate.expires
        monkeypatch.setattr(ai_runtime.dt_util, "utcnow", lambda: expires)
        assert not runtime.revalidation_pending
        assert _consider_market(runtime, "changed", options=_OPTIONS, now=expires) is None
        runtime.accepted(check.candidate.revision)
        assert runtime.published is None
        assert runtime.status == "ai_expired"
        runtime.reset("ai_disabled")
        assert not await runtime.async_wait_for_response()

    asyncio.run(run())


@pytest.mark.parametrize("reply_ready", [False, True])
@pytest.mark.parametrize("committed", [False, True])
def test_pending_market_refresh_keeps_a_revalidatable_schedule(monkeypatch, reply_ready, committed) -> None:
    async def run():
        check = await _start_market_revalidation(monkeypatch, _decode(_reply()))
        if committed:
            check.runtime.accepted(check.candidate.revision)
        if reply_ready:
            assert await check.runtime.async_wait_for_response()
            assert check.runtime.decision is not check.candidate
        latest = check.consider("changed again")
        assert latest is not None
        assert latest.expires == check.candidate.expires
        assert not check.runtime.valid(check.candidate.revision, _NOW)
        assert check.runtime.published is None
        check.runtime.accepted(latest.revision)
        assert await check.runtime.async_wait_for_response()
        assert check.runtime.decision is check.runtime.published is latest

    asyncio.run(run())


@pytest.mark.parametrize("published", [False, True])
def test_rejected_revalidation_cannot_displace_or_outlive_a_fast_reply(monkeypatch, published) -> None:
    async def run():
        check = await _start_market_revalidation(monkeypatch, _decode(_reply()))
        if published:
            check.runtime.accepted(check.candidate.revision)
        assert await check.runtime.async_wait_for_response()
        reply = check.runtime.decision
        check.runtime.reject_projection(check.candidate, "ai_ev_price_limit")
        assert not check.runtime.valid(check.candidate.revision, _NOW)
        assert check.runtime.decision is reply
        assert check.runtime.status == "ai_response_ready"
        assert check.consider("newer") is None

    asyncio.run(run())


@pytest.mark.parametrize("commit_first", [False, True])
@pytest.mark.parametrize("failure", ["ai_timeout", "ai_provider_failed", "ai_invalid_version"])
def test_revalidation_survives_only_temporary_outages(monkeypatch, commit_first, failure) -> None:
    async def run():
        transient = failure != "ai_invalid_version"
        error = ScheduleError(failure) if transient else ai_runtime.InvalidScheduleReply(failure)
        check = await _start_market_revalidation(monkeypatch, error)
        if commit_first:
            check.runtime.accepted(check.candidate.revision)
        assert await check.runtime.async_wait_for_response() is transient
        assert check.runtime.valid(check.candidate.revision, _NOW, published_only=True) is (commit_first and transient)
        if not commit_first:
            check.runtime.accepted(check.candidate.revision)
        assert check.runtime.valid(check.candidate.revision, _NOW, published_only=True) is transient
        assert not check.runtime.valid(check.candidate.revision, check.candidate.expires)
        assert check.runtime.status == failure
        if transient:
            elapsed = 5
            assert check.consider("another reading", advance_monotonic_minutes=elapsed) is not None
            assert not check.runtime.pending

    asyncio.run(run())


@pytest.mark.parametrize("timeout_first", [True, False])
def test_revalidation_rejection_preserves_outage_backoff(monkeypatch, timeout_first) -> None:
    async def run():
        check = await _start_market_revalidation(monkeypatch, ScheduleError("ai_timeout"))
        if timeout_first:
            assert await check.runtime.async_wait_for_response()
        check.runtime.reject_projection(
            check.candidate,
            "ai_ev_price_limit",
            clear_provider_backoff=True,
        )
        assert not await check.runtime.async_wait_for_response()
        assert not check.runtime.valid(check.candidate.revision, _NOW)
        elapsed = 5
        assert check.consider("changed", advance_monotonic_minutes=elapsed) is None
        assert not check.runtime.pending
        remaining = _OPTIONS[CONF_AI_PLANNING_REFRESH_INTERVAL] - elapsed
        assert check.runtime.wake_at(_NOW) == _NOW + timedelta(minutes=remaining)

    asyncio.run(run())


def test_superseded_retry_reply_cannot_mark_an_old_schedule_as_new(monkeypatch) -> None:
    async def run():
        elapsed = 0
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 1, CONF_AI_TIMEOUT_SECONDS: 120}
        replies = [_decode(_reply(_action())), ScheduleError("ai_timeout"), _decode(_reply())]
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed, replies=replies)

        def consider(identity):
            return _consider_market(runtime, identity, options=options, now=utcnow())

        consider("initial")
        original = await _publish_initial_response(runtime)
        elapsed = 60
        candidate = consider("changed")
        runtime.accepted(candidate.revision)
        assert await runtime.async_wait_for_response()
        assert runtime.status == "ai_timeout"
        elapsed = 140
        consider("changed")
        assert await runtime.async_wait_for_response()
        assert runtime.status == "ai_response_ready"
        elapsed = 141
        checked = consider("new reading")
        assert checked.schedule is original.schedule
        assert runtime.status != "ai_response_ready"
        runtime.accepted(checked.revision)
        elapsed = 180
        assert consider("new reading") is None
        assert not runtime.pending
        assert provider.await_count == 3

    asyncio.run(run())


@pytest.mark.parametrize("expired", [True, False])
def test_changed_market_requires_new_commit_within_original_lease(monkeypatch, expired) -> None:
    async def run():
        provider = AsyncMock(return_value=_decode(_reply(_action())))
        runtime = _provider_runtime(monkeypatch, provider)
        context = _context()
        end = _NOW + timedelta(hours=1)

        def consider(identity, deadline):
            return runtime.consider(
                identity,
                context,
                _OPTIONS,
                _TARGETS,
                end,
                _NOW,
                projection_identity="same",
                evidence=AIEvidence(deadline),
            )

        consider("initial", end)
        original = await _publish_initial_response(runtime)
        if expired:
            assert consider("expired", _NOW) is None
            assert runtime.published is None
            return
        deadline = _NOW + timedelta(minutes=2)
        candidate = consider("changed", deadline)
        assert runtime.published is None
        assert not runtime.valid(original.revision, _NOW)
        assert candidate.expires == deadline
        plan, _ = project(
            DryRunPlanner(_OPTIONS), context, candidate.schedule, status="ai_accepted", revision=candidate.revision
        )
        runtime.accepted(plan.decision_audit["ai_revision"])
        assert runtime.published is candidate
        refreshed = consider("higher", end)
        assert refreshed.expires == deadline
        with pytest.raises(ScheduleError, match="ai_ev_price_limit"):
            project(
                DryRunPlanner({**_OPTIONS, CONF_EV_PRICE_LIMIT_ENABLED: True, CONF_EV_MAX_IMPORT_PRICE: 0.1}),
                context,
                refreshed.schedule,
                status="ai_accepted",
            )
        runtime.reject_projection(refreshed, "ai_ev_price_limit")
        assert runtime.published is None
        assert consider("newer", end) is None
        provider.assert_awaited_once()

    asyncio.run(run())


def test_export_cooldown_end_keeps_only_existing_authority_until_refresh(monkeypatch) -> None:
    async def run():
        context = _context()
        context.input_health = InputHealth.DEGRADED
        provider = AsyncMock(return_value=_decode(_reply(_action())))
        clock = 0.0
        monkeypatch.setattr(ai_runtime, "monotonic", lambda: clock)
        runtime = _provider_runtime(monkeypatch, provider)
        end = _NOW + timedelta(hours=1)
        runtime.consider("same", context, _OPTIONS, _TARGETS, end, _NOW)
        assert await runtime.async_wait_for_response()
        accepted = runtime.decision
        runtime.accepted(accepted.revision)
        context.input_health = InputHealth.HEALTHY
        expanded = {**_TARGETS, "export_limit": "export"}
        assert runtime.consider("same", context, _OPTIONS, expanded, end, _NOW) is accepted
        assert runtime.published is accepted
        provider.assert_awaited_once()
        clock = 60 * _OPTIONS[CONF_AI_PLANNING_REFRESH_INTERVAL]
        assert runtime.consider("same", context, _OPTIONS, expanded, end, _NOW) is accepted
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2
        assert runtime.consider("same", context, _OPTIONS, _TARGETS, end, _NOW) is None
        assert runtime.published is None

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
        monkeypatch.setattr(
            ai_runtime,
            "async_request_schedule",
            AsyncMock(
                side_effect=[
                    _decode(_reply(_action())),
                    _decode(_reply()),
                ]
            ),
        )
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
        runtime.consider(
            "steady", _context(), {**_OPTIONS, CONF_AI_TIMEOUT_SECONDS: 1}, _TARGETS, _NOW + timedelta(hours=1), _NOW
        )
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
            options={CONF_DECISION_SOURCE: "ai"},
            data=object(),
            ai_planning=SimpleNamespace(async_wait_for_response=AsyncMock(return_value=False)),
            _mark_forced_refresh=Mock(),
            _resume_ev_capacity_after_validation=Mock(),
            _ai_plan_current=Mock(return_value=False),
        )

        async def publish():
            coordinator._last_startup_auto_recovery_validation = {"committed": True, "safe": True}

        coordinator.async_refresh = publish
        assert await _async_run_startup_auto_recovery_validation(coordinator) == (
            False,
            "validation_ai_schedule_unavailable",
        )
        assert not coordinator._startup_auto_recovery_validation_active
        coordinator._resume_ev_capacity_after_validation.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("closed", "identity", "targets", "end", "reason"),
    [
        (True, "steady", _TARGETS, _NOW + timedelta(hours=1), "ai_disabled"),
        (False, "steady", {}, _NOW + timedelta(hours=1), "ai_no_eligible_inputs"),
        (False, None, _TARGETS, _NOW + timedelta(hours=1), "ai_input_fingerprint_unavailable"),
        (False, "steady", _TARGETS, _NOW, "ai_forecast_horizon_expired"),
    ],
)
def test_ai_admission_reports_why_it_skips_a_schedule(closed, identity, targets, end, reason) -> None:
    spawn = Mock()
    runtime = ai_runtime.AIPlanningRuntime(None, spawn, Mock())
    runtime.closed = closed
    runtime.published = runtime.decision = ai_runtime.Decision(
        1,
        _decode(_reply()),
        _NOW + timedelta(minutes=15),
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
    monkeypatch,
    failure,
    expected,
    retained,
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
        assert runtime.wake_at(_NOW) == _NOW + timedelta(minutes=15)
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
        assert runtime.wake_at(now()) == _NOW + timedelta(minutes=15)

        elapsed[0] = 900
        runtime.consider("new", _context(), _OPTIONS, _TARGETS, end, now())
        assert await runtime.async_wait_for_response()
        assert requests == 2

    asyncio.run(run())


def test_expired_evidence_blocks_publication_without_provider_backoff(monkeypatch) -> None:
    async def run() -> None:
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)

        def consider(deadline):
            return runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now(), evidence=AIEvidence(deadline))

        for start in (0, 900):
            elapsed = start
            deadline = now() + timedelta(seconds=5)
            next_request = now() + timedelta(minutes=15)
            consider(deadline)
            elapsed += 5
            assert not await runtime.async_wait_for_response()
            assert runtime.status == "ai_evidence_expired"
            assert runtime.published is None
            assert consider(next_request) is None
            assert not runtime.pending
            assert runtime.wake_at(now()) == next_request

        elapsed = 1800
        evidence_until = _NOW + timedelta(minutes=31)
        consider(evidence_until)
        assert await runtime.async_wait_for_response()
        decision = runtime.decision
        assert decision is not None
        runtime.accepted(decision.revision)
        assert runtime.wake_at(now()) == evidence_until

        assert provider.await_count == 3
        elapsed = 1860
        assert runtime.consider("steady", _context(), _OPTIONS, _TARGETS, end, now()) is None
        assert runtime.status == "ai_expired"
        assert not runtime.valid(decision.revision, now(), published_only=True)

    asyncio.run(run())


def test_in_flight_export_reconciliation_defers_a_new_request(monkeypatch) -> None:
    async def run() -> None:
        elapsed = 0
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)

        assert (
            runtime.consider(
                "settling",
                _context(),
                _OPTIONS,
                _TARGETS,
                end,
                _NOW,
                request_allowed=False,
            )
            is None
        )
        provider.assert_not_awaited()
        assert not runtime.pending
        # The request is due, but reconciliation must complete before another wakeup.
        assert runtime.wake_at(_NOW, catch_up=True) is None

        targets = {**_TARGETS, "export_limit": "export"}
        assert runtime.consider("settled", _context(), _OPTIONS, targets, end, _NOW) is None
        assert await runtime.async_wait_for_response()
        provider.assert_awaited_once()
        assert provider.await_args.args[4] == targets

        runtime.accepted(runtime.decision.revision)
        for tick, allowed in ((900, False), (930, True), (1799, True)):
            elapsed = tick
            now = utcnow()
            runtime.consider("settled", _context(), _OPTIONS, targets, end, now, request_allowed=allowed)
            assert not runtime.pending
            provider.assert_awaited_once()
        assert runtime.wake_at(now) == _NOW + timedelta(minutes=30)
        elapsed = 1800
        runtime.consider("settled", _context(), _OPTIONS, targets, end, _NOW + timedelta(minutes=30))
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("minutes", [1, 15, 240])
def test_input_reset_cannot_advance_the_next_ai_request(monkeypatch, minutes) -> None:
    async def run():
        elapsed = 0
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: minutes}
        end = _NOW + timedelta(hours=8)

        def consider(identity):
            return runtime.consider(identity, _context(), options, _TARGETS, end, utcnow())

        consider("initial")
        first = await _publish_initial_response(runtime)
        runtime.reset("ai_inputs_changed", preserve_request_cadence=True)
        elapsed = minutes * 60 - 1
        assert consider("different") is None
        assert not runtime.valid(first.revision, _NOW, published_only=True)
        assert not runtime.pending
        assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=minutes)
        provider.assert_awaited_once()
        elapsed += 1
        assert consider("different") is None
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2

    asyncio.run(run())


def test_late_reply_skips_the_occupied_timer_slot(monkeypatch) -> None:
    async def run():
        elapsed = 0
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 1, CONF_AI_TIMEOUT_SECONDS: 120}

        def consider():
            return runtime.consider("same", _context(), options, _TARGETS, _NOW + timedelta(hours=1), utcnow())

        consider()
        elapsed = 75
        assert await runtime.async_wait_for_response()
        runtime.accepted(consider().revision)
        assert not runtime.pending
        assert runtime.wake_at(utcnow()) == _NOW + timedelta(seconds=120)
        elapsed = 120
        consider()
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2

    asyncio.run(run())


def test_locally_rejected_proposal_retries_on_the_timer(monkeypatch) -> None:
    async def run() -> None:
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)
        runtime.consider("same", _context(), _OPTIONS, _TARGETS, end, now())
        assert await runtime.async_wait_for_response()
        rejected = runtime.decision
        assert rejected is not None
        elapsed = 4
        runtime.reject("ai_action_dwell", clear_provider_backoff=True)
        assert runtime.status == "ai_action_dwell"
        assert not runtime.valid(rejected.revision, now())
        assert runtime.wake_at(now()) == _NOW + timedelta(minutes=15)

        elapsed = 899
        assert runtime.consider("same", _context(), _OPTIONS, _TARGETS, end, now()) is None
        assert not runtime.pending
        provider.assert_awaited_once()

        elapsed = 900
        assert runtime.consider("same", _context(), _OPTIONS, _TARGETS, end, now()) is None
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2
        assert not runtime.valid(rejected.revision, now())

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


def test_timed_refresh_respects_interval_and_pending_shutdown(monkeypatch) -> None:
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
        elapsed[0] = 899
        assert runtime.consider("same", _context(), _OPTIONS, _TARGETS, expires, _NOW) is first
        assert len(tasks) == 1
        elapsed[0] = 900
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
            CONF_ENPHASE_PROFILE: entity,
            CONF_ENPHASE_AI_PROFILE: baseline,
            CONF_ENPHASE_SELF_CONSUMPTION_PROFILE: requested,
        }
        options = {**_OPTIONS, CONF_DRY_RUN: False, CONF_ENPHASE_CONTROL_ENABLED: True}
        executor = Executor(store, hass=hass, entry_data=entry_data, options=options)
        await store.async_save_production(
            {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(entry_data, options),
            }
        )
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
            "ai-profile",
            plan.plan_id,
            _NOW,
            end,
            ActionAsset.ENPHASE,
            ActionKind.SET_PROFILE,
            {"profile": requested, AI_WINDOW: _NOW.isoformat(), AI_END: end.isoformat()},
            [],
            [],
            1.0,
            1.0,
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
        await gateway.store.async_save_production(
            {
                "armed": True,
                "dry_run_ready_cycles": 3,
                "dry_run_evidence_fingerprint": production_evidence_fingerprint(EXPORT_DATA, options),
            }
        )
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
            action,
            now,
            dispatch_guard=lambda: None if current else "plan_superseded_before_dispatch",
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
        (
            ActionAsset.ENPHASE_EXPORT_LIMIT,
            ActionKind.SET_EXPORT_LIMIT,
            "export",
            "enphase_export_limit",
            {"baseline": {"watts": None}},
        ),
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
            await reopened.async_save_ownership(
                {name: value for name, value in reopened.data["ownership"].items() if name != key}
            )

        executor = SimpleNamespace(store=reopened, async_restore_device_control=AsyncMock(side_effect=restore))
        await async_finish_ends(executor, end - timedelta(seconds=1))
        executor.async_restore_device_control.assert_not_called()
        await async_finish_ends(executor, end)
        executor.async_restore_device_control.assert_awaited_once()
        assert not active_ends(reopened.data["ownership"])
        await hass.async_stop(force=True)

    asyncio.run(run())


@pytest.mark.parametrize(
    "interruption",
    [
        "staged_revocation",
        "commit_failed",
        "source_changes_after_authorization",
        "queued_update",
        "concurrent_update",
    ],
)
def test_restart_recovers_the_latest_durable_continuation(tmp_path, monkeypatch, interruption) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        store = PlannerStore(hass, "ai-continuation")
        await store.async_load()
        await store.async_save_ownership(
            {
                "ev_smart_charging_command_entity_id": "switch.charger",
                "manual_hvac_override_expires_at": (_NOW + timedelta(hours=1)).isoformat(),
            }
        )
        plan, _ = project(DryRunPlanner(_OPTIONS), _context(), _decode(_reply(_action())), status="ai_accepted")
        executor = SimpleNamespace(store=store, ai_continuation_verified=lambda *_: True)
        action = plan.actions[0]
        prior = datetime.fromisoformat(action.desired_state[AI_END])
        assert await async_reserve_end(executor, action, _NOW)
        longer = prior + timedelta(minutes=15)
        continuation = replace(
            action,
            desired_state={
                **action.desired_state,
                AI_CONTINUATION: prior.isoformat(),
                AI_END: longer.isoformat(),
            },
        )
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
        await store.async_save_ownership(
            {
                "ev_smart_charging_command_entity_id": "switch.charger",
                "enphase_profile": "Prior profile",
            }
        )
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
        (ActionAsset.DAIKIN, "hvac_control", {"phase": "preconditioning"}, {"occupancy_state": OccupancyState.UNKNOWN}),
        (ActionAsset.ENPHASE, "enphase_profile", "Prior Profile", {"current_battery_soc_percent": 1}),
        (ActionAsset.EV, "ev_smart_charging_state", {"switch.charger": "off"}, {"current_ev_soc_percent": 80}),
    ],
)
def test_local_safety_releases_ai_ownership_before_scheduled_end(
    tmp_path,
    asset,
    key,
    owned,
    unsafe_inputs,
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


@pytest.mark.parametrize("as_list", [True, False])
def test_mixed_running_zones_ai_receives_only_anonymous_limits(as_list) -> None:
    context, options = powercalc_afternoon(_NOW)
    from custom_components.ha_energy_planner.climate_inputs import read_climate_inputs

    states = {
        "climate.private_main": SimpleNamespace(state="cool"),
        "climate.private_bed": SimpleNamespace(state="off"),
        "climate.private_unknown": SimpleNamespace(state="cool", attributes={"assumed_state": True}),
    }
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get), config=SimpleNamespace(currency="AUD"))
    entities = ["switch.private_main", "", *(f" {entity} " for entity in states)]
    data = {"climate_zone_entities": entities if as_list else ",".join(entities)}
    context.climate_inputs.update(read_climate_inputs(hass, data, options, _NOW, _NOW + timedelta(hours=12), {}))
    context.climate_inputs["power_source_type"] = "estimated"
    assert context.climate_inputs["zones"] == {}
    message = instructions(context, options, {"export_limit": "export"})
    data = request_snapshot(message)
    assert "private" not in message and "climate" not in data
    assert "Never request zone changes" in message
    assert data["zone_limits"] == {
        "individual_control": False,
        "climate_offered": False,
        "thermostat_enabled": [True, False, False],
    }


def test_request_includes_only_qualified_thermal_and_forecast_metrics() -> None:
    from custom_components.ha_energy_planner.ai_schedule import forecast_errors

    context = _context()
    context.current_hvac_mode = "private"
    context.occupied_temperature_low_c = 19
    context.occupied_temperature_high_c = 24
    context.current_hvac_temperature_c = 18
    context.ai_power_kw = {"grid": -2, "battery": 1, "hvac": 1.4, "private": 123}
    context.ai_forecast_errors = forecast_errors(
        {
            "pv_forecast_kw": {
                "buckets": {
                    "0": {"enabled": True, "calibrated_abs_pct_error_sum": 0.3, "holdout_sample_count": 3},
                    "1": {"raw_abs_pct_error_sum": 0.5, "holdout_sample_count": 1},
                    "2": {},
                }
            }
        },
        {"status": "ready", "validation": {"mae_kw": 0.4}},
    )
    context.climate_inputs["thermal_model"] = {
        "sources": {
            "head": {
                "buckets": {
                    "heat": {"last_at": _NOW.isoformat(), "count": 15, "minutes": 100, "rate_c_per_hour": 2},
                }
            }
        }
    }
    context.climate_engine = {
        "modes": {"heat": {"ready": True}},
        "model": {
            "physical": {"heat": {"active_power": 1.5}, "cool": {"active_power": 4}},
        },
    }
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
        runtime, request = _runtime_with_history(monkeypatch)
        context = _context()
        record = {
            "decision_source": "ai",
            "kind": "ev_start",
            "attempted_at": _NOW.isoformat(),
            "result": "applied",
            "reason": "private",
            "service_target": "switch.private",
        }
        context.ai_results = recent_results(
            [
                record,
                {**record, "result": "private"},
                {**record, "decision_source": "deterministic"},
                {**record, "attempted_at": (_NOW - timedelta(days=2)).isoformat()},
                {**record, "attempted_at": "bad"},
            ],
            _NOW,
        )
        assert runtime.consider("changed", context, _OPTIONS, _TARGETS, _NOW + timedelta(hours=1), _NOW) is None
        await runtime._task
        request.assert_awaited_once()
        payload = instructions(request.await_args.args[2], _OPTIONS, _TARGETS)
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
        "solar_holdout_mape_percent": None,
        "load_validation_mae_kw": None,
    }


@pytest.mark.parametrize("expired", [True, False])
def test_ai_preparation_does_not_send_expired_or_obsolete_requests(monkeypatch, expired: bool) -> None:
    from homeassistant.components import ai_task

    async def run() -> None:
        generate = AsyncMock()
        monkeypatch.setattr(ai_task, "async_generate_data", generate)
        prepare = AsyncMock(return_value=("prepared", set()))
        hass = SimpleNamespace(
            states=SimpleNamespace(get=lambda _: SimpleNamespace(state="ready")),
            services=SimpleNamespace(has_service=lambda *_: True),
            async_add_executor_job=prepare,
        )
        deadline = asyncio.get_running_loop().time() + (-1 if expired else 10)
        with pytest.raises(ScheduleError, match="ai_timeout" if expired else "ai_provider_unavailable"):
            await async_request_schedule(
                hass,
                "ai_task.test",
                _context(),
                _OPTIONS,
                {"heat": "climate"},
                _NOW + timedelta(hours=1),
                deadline,
                lambda: False,
            )
        prepare.assert_awaited_once()
        generate.assert_not_awaited()

    asyncio.run(run())


def test_ai_positive_export_pair_keeps_one_deadline_and_checks_both_blocks(tmp_path, monkeypatch):
    context = _context()
    middle = _NOW + timedelta(minutes=30)
    end = middle + timedelta(minutes=30)
    blocks = [
        {"start": start.isoformat(), "end": stop.isoformat(), "watts": None, "price": price, "confidence": 1}
        for start, stop, price in [(_NOW, middle, 0.03), (middle, end, 0.05)]
    ]
    context.export_limit = {
        "ready": True,
        "feedback_ready": True,
        "feedback": {"watts": 0},
        "blocks": blocks,
    }
    options = {**_OPTIONS, CONF_ENPHASE_EXPORT_LIMIT_CONTROL_ENABLED: True}
    targets = {"export_limit": "export"}
    data = request_snapshot(instructions(context, options, targets))
    assert data["export_intervals"] == [[_NOW.isoformat(), end.isoformat(), "disabled"]]
    row = dict(
        operation="export_limit", target="export", setting="disabled", start=_NOW.isoformat(), end=end.isoformat()
    )

    async def request_pair():
        from homeassistant.components import ai_task

        hass = HomeAssistant(str(tmp_path))
        hass.states.async_set("ai_task.test", "ready")
        services.async_setup_services(hass)
        provider = AsyncMock()
        monkeypatch.setattr(ai_task, "async_generate_data", provider)

        async def reply(action):
            provider.return_value = GenDataTaskResult("fake", _reply(action)["data"])
            return await async_request_schedule(hass, "ai_task.test", context, options, targets, end)

        try:
            with pytest.raises(ScheduleError, match="ai_export_tariff_mismatch"):
                await reply({**row, "end": middle.isoformat()})
            context.ev_evidence["ai_owned_until"] = {"export": middle.isoformat()}
            with pytest.raises(ScheduleError, match="ai_export_tariff_mismatch"):
                await reply(row)
            context.ev_evidence.pop("ai_owned_until")
            return await reply(row)
        finally:
            await hass.async_stop(force=True)

    schedule = asyncio.run(request_pair())
    planner = DryRunPlanner(options)
    late = replace(context, created_at=middle - timedelta(minutes=10))
    assert request_snapshot(instructions(late, options, targets))["export_intervals"] == [
        [late.created_at.isoformat(), end.isoformat(), "disabled"]
    ]
    delayed = replace(schedule, actions=(replace(schedule.actions[0], start=late.created_at),))
    late_plan, _ = project(planner, late, delayed, status="ai_accepted", new_response=True)
    assert late_plan.actions[0].desired_state[AI_END] == end.isoformat()
    plan, projected = project(planner, context, schedule, status="ai_accepted", new_response=True)
    (action,) = plan.actions
    assert action.desired_state[AI_END] == end.isoformat()
    assert action.desired_state["tariff_block"] == blocks[0]
    assert action.desired_state["next_tariff_block"] == blocks[1]
    assert control_signature(action)["next_tariff_block"] == blocks[1]
    record = {"intent": control_signature(action), "end": end.isoformat()}
    ownership = {
        "ai_control_ends": {"enphase_export_limit": record},
        "enphase_export_limit": {"baseline": {"watts": 0}},
    }
    executor = SimpleNamespace(
        store=SimpleNamespace(data={"ownership": ownership}), options=options, async_restore_device_control=AsyncMock()
    )
    asyncio.run(async_finish_ends(executor, _NOW, context))
    executor.async_restore_device_control.assert_not_called()
    second_period = replace(context, created_at=middle, export_limit={"blocks": blocks[1:]})
    asyncio.run(async_finish_ends(executor, middle, second_period))
    executor.async_restore_device_control.assert_not_called()
    assert projected.export_limit["scheduled_blocks"] == blocks
    for current, remaining in ((context, blocks), (second_period, blocks[1:])):
        retained, snapshot = project(
            planner,
            current,
            schedule,
            status="ai_accepted",
            active_ends={"export": end},
        )
        assert not retained.actions
        assert snapshot.export_limit["scheduled_blocks"] == remaining
    valid = record["intent"]
    record.update(intent={"tariff_block": blocks[0]}, end=middle.isoformat())
    asyncio.run(async_finish_ends(executor, _NOW, context))
    executor.async_restore_device_control.assert_not_called()
    record["end"] = end.isoformat()
    for invalid in (
        {**valid, "next_tariff_block": {}},
        {"tariff_block": blocks[0]},
        {"next_tariff_block": blocks[1]},
        {**valid, "tariff_block": {"end": blocks[0]["end"]}},
    ):
        record["intent"] = invalid
        asyncio.run(async_finish_ends(executor, _NOW, context))
        executor.async_restore_device_control.assert_awaited_once()
        executor.async_restore_device_control.reset_mock()
    record["intent"] = valid
    last_pv = context.slots[-1].pv_forecast_kw
    for unsafe in (None, 100):
        context.slots[-1].pv_forecast_kw = unsafe
        asyncio.run(async_finish_ends(executor, middle, second_period))
        executor.async_restore_device_control.assert_awaited_once()
        executor.async_restore_device_control.reset_mock()
    assert request_snapshot(instructions(context, options, targets))["export_intervals"] == [
        [_NOW.isoformat(), middle.isoformat(), "disabled"]
    ]
    with pytest.raises(ScheduleError, match="grid_export_limit_exceeded"):
        project(planner, context, schedule, status="ai_accepted", new_response=True)
    original_pv = context.slots[0].pv_forecast_kw
    context.slots[0].pv_forecast_kw = None
    assert not request_snapshot(instructions(context, options, targets))["export_intervals"]
    context.slots[0].pv_forecast_kw = original_pv
    context.slots[-1].pv_forecast_kw = last_pv
    blocks[1].update(price=-0.01, watts=0)
    asyncio.run(async_finish_ends(executor, _NOW, context))
    executor.async_restore_device_control.assert_awaited_once()
    with pytest.raises(ScheduleError, match="ai_export_tariff_mismatch"):
        project(planner, context, schedule, status="ai_accepted", new_response=True)


def test_cooling_schedule_cannot_claim_no_opportunity() -> None:
    reply = _reply({**_action(), "operation": "cool", "target": "climate", "temperature_c": 19})
    reply["data"]["rationale"] = "no_opportunity"
    with pytest.raises(ScheduleError, match="ai_invalid_rationale"):
        decode_schedule(reply, targets={"cool": "climate"}, start=_NOW, end=_NOW + timedelta(hours=1))


@asynccontextmanager
async def _local_store(tmp_path: Path) -> AsyncIterator[PlannerStore]:
    hass = HomeAssistant(str(tmp_path))
    try:
        yield PlannerStore(hass, "local")
    finally:
        await hass.async_stop(force=True)


def test_local_preparation_tariff_boundary_and_audit(tmp_path) -> None:
    from custom_components.ha_energy_planner.climate_inputs import read_climate_inputs

    context, options = powercalc_afternoon(_NOW)
    planner = DryRunPlanner(options)
    tariff = SimpleNamespace(state="0.045", attributes={})
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: tariff))

    def project_with_import_interval(start, end):
        tariff.attributes = {"start_time": start, "end_time": end}
        inputs = read_climate_inputs(
            hass,
            {"amber_import_price_entity": "sensor.price"},
            options,
            _NOW,
            _NOW + timedelta(hours=4),
            {},
            tariff_intervals=[],
        )
        context.climate_inputs["import_interval"] = inputs["import_interval"]
        return project(planner, context, _decode(_reply()), status="ai_accepted")[0]

    for start, end in [
        (_NOW - timedelta(minutes=30), _NOW),
        (_NOW, "bad"),
        (_NOW + timedelta(seconds=1), _NOW + timedelta(minutes=30)),
    ]:
        plan = project_with_import_interval(start, end)
        assert not plan.actions
        assert plan.device_plans["climate"]["preconditioning"]["reason"] == "import_interval_pending"
        assert "Waiting for an import price" in plan.device_plans["climate"]["preconditioning"]["summary"]
    deadline = _NOW + timedelta(seconds=25)
    for price in ("0.04505", "0.04495"):
        tariff.state = price
        assert project_with_import_interval(_NOW, deadline).actions
    tariff.state = "0.045051"
    assert not project_with_import_interval(_NOW.isoformat(), deadline.isoformat()).actions
    tariff.state = "0.045"
    plan = project_with_import_interval(_NOW.isoformat(), deadline.isoformat())
    assert not _inside_execution_window(plan.actions[0], deadline)
    assert "Local tariff" in plan.decision_audit["ai_rationale"]

    from custom_components.ha_energy_planner.storage import _audit_entry

    audit = _audit_entry({"decision_source": "ai", "desired_state": plan.actions[0].desired_state})
    assert _audit_entry(audit)["planning_source"] == "local_tariff"

    async def check_history():
        async with _local_store(tmp_path) as store:
            plan.decision_audit["ai_rationale"] = "Reworded display summary"
            store.record_plan(plan, calendar_events=None)
            assert store.data["ai_decisions"][-1]["summary"]["rationale"] == "local_tariff"

    asyncio.run(check_history())


def test_shared_airflow_respects_tighter_bedroom_band() -> None:
    context, options = powercalc_afternoon(_NOW)
    bedroom = {"temperature": 21.92, "low": 21, "high": 22}
    context.climate_inputs["zones"] = {"switch.main": {"temperature": 23.4}, "switch.bed": bedroom}
    planner = DryRunPlanner(options)
    plan, _ = project(planner, context, _decode(_reply()), status="ai_accepted")
    assert not plan.actions
    assert plan.device_plans["climate"]["preconditioning"]["reason"] == "shared_room_margin"
    assert "sharing airflow" in plan.device_plans["climate"]["preconditioning"]["summary"]
    bedroom["temperature"] = 22.2
    plan, _ = project(planner, context, _decode(_reply()), status="ai_accepted")
    assert plan.actions
    context.hvac_control = dict(plan.actions[0].desired_state)
    bedroom["temperature"] = 21.8
    assert planner.hvac_policy.tariff_preparation(deepcopy(context))
    bedroom["temperature"] = 21.3
    assert not planner.hvac_policy.tariff_preparation(deepcopy(context))


def test_positive_export_hold_reprojects_only_when_settled(tmp_path) -> None:
    context, options = powercalc_afternoon(_NOW)
    context.export_limit.update(
        feedback={"watts": None},
        blocks=[
            {
                "watts": None,
                "price": 0.08,
                "confidence": 1.0,
                "start": _NOW.isoformat(),
                "end": (_NOW + timedelta(minutes=30)).isoformat(),
            }
        ],
    )
    targets = {"export_limit": "export"}
    assert _confirmed_export_hold(context, targets, {})
    assert not _confirmed_export_hold(context, targets, {"climate": {}})

    async def check_owned_hold():
        async with _local_store(tmp_path) as store:
            plan, _ = project(DryRunPlanner(options), context, _decode(_reply()), status="ai_accepted")
            assert await async_reserve_end(SimpleNamespace(store=store), plan.actions[0], _NOW)
            assert _confirmed_export_hold(context, targets, control_windows(store.data["ownership"]))

    asyncio.run(check_owned_hold())
    context.export_limit["blocks"].append({"watts": 0, "price": -0.01})
    assert not _confirmed_export_hold(context, targets, {})


def test_shared_heating_margin_and_missing_bounds() -> None:
    from custom_components.ha_energy_planner.zone_control import shared_room_at_limit

    context, _ = powercalc_afternoon(_NOW)
    context.occupied_temperature_high_c = None
    context.climate_inputs["zones"] = {
        "switch.main": {"temperature": 19},
        "switch.bed": {"temperature": 21.4, "high": 22},
    }
    assert shared_room_at_limit(context, {"hvac_mode": "heat", "target_temperature": 24})


@pytest.mark.parametrize("require_both", [False, True])
def test_tighter_paired_room_waits_for_headroom(require_both) -> None:
    context, options = powercalc_afternoon(_NOW)
    _configure_rooms(context, options, bed=22, require_both=require_both)
    bedroom = context.climate_inputs["zones"]["switch.bed"]
    context.climate_inputs["ai_mode"] = True
    context.climate_inputs["zones"]["switch.main"]["cooling_equipment_offset_c"] = -2
    bedroom.update(temperature=21.92, low=21, high=22)
    planner = DryRunPlanner(options)
    plan, _ = project(planner, context, _decode(_reply()), status="ai_accepted")
    if require_both:
        assert not plan.actions
        assert plan.device_plans["climate"]["preconditioning"]["reason"] == "minimum_airflow_unproven"
    else:
        assert plan.actions[0].desired_state["zone_power"] == {"switch.main": "on", "switch.bed": "off"}
        bedroom["temperature"] = 22.0
        action = planner.hvac_policy.tariff_preparation(deepcopy(context))
        assert action.desired_state["zone_power"]["switch.bed"] == "off"
        bedroom["temperature"] = 22.1
        action = planner.hvac_policy.tariff_preparation(deepcopy(context))
        assert action.desired_state["zone_power"]["switch.bed"] == "on"
        context.hvac_control = action.desired_state
        bedroom["temperature"] = 21.8
        updated = planner.hvac_policy.tariff_preparation(deepcopy(context))
        assert updated.desired_state["zone_power"]["switch.bed"] == "on"
        bedroom["temperature"] = 21.3
        updated = planner.hvac_policy.tariff_preparation(deepcopy(context))
        assert updated.desired_state["zone_power"]["switch.bed"] == "off"


def test_expired_live_import_blocks_local_start_despite_valid_forecast() -> None:
    from custom_components.ha_energy_planner.climate_inputs import read_climate_inputs
    from custom_components.ha_energy_planner.forecasts import live_import_interval

    path = Path(__file__).parent / "fixtures/live_schema/amber_expired_import_interval.json"
    fixture = json.loads(path.read_text())
    states = {key: SimpleNamespace(**row) for key, row in fixture["states"].items()}
    now = datetime.fromisoformat(fixture["now"])
    context, options = powercalc_afternoon(now)
    context.climate_inputs = read_climate_inputs(
        SimpleNamespace(states=states),
        fixture["data"],
        options,
        now,
        datetime.fromisoformat(fixture["end"]),
        {},
    )
    current = context.climate_inputs["tariff_intervals"][0]
    context.slots[0].import_price = current["price"]
    assert current["price"] == context.climate_inputs["import_interval"]["price"]
    plan, _ = project(DryRunPlanner(options), context, _decode(_reply()), status="ai_accepted")
    assert not plan.actions
    assert plan.device_plans["climate"]["preconditioning"]["reason"] == "import_interval_pending"
    context.climate_inputs["import_interval"].update(start_time=current["start"], end_time=current["end"])
    fresh, _ = project(DryRunPlanner(options), context, _decode(_reply()), status="ai_accepted")
    assert fresh.actions
    assert live_import_interval({"startTime": now, "start_time": _NOW}, None) == {"start_time": None}


def test_expired_price_bridge_rejects_missing_or_late_evidence() -> None:
    from custom_components.ha_energy_planner.ai_ownership import _owned_price_context

    context, options = powercalc_afternoon(_NOW)
    context.climate_inputs["import_interval"] = {"end_time": _NOW.isoformat()}
    assert not _owned_price_context(context, _NOW, options)
    context.climate_inputs["import_interval"]["start_time"] = (_NOW - timedelta(minutes=30)).isoformat()
    context.climate_inputs["tariff_intervals"] = [
        {
            "start": _NOW.isoformat(),
            "end": (_NOW + timedelta(minutes=30)).isoformat(),
            "price": 0.38,
        }
    ]
    assert not _owned_price_context(context, _NOW, options)
    context.slots[0].import_price = 0.38
    assert _owned_price_context(context, _NOW, options)
    context.slots[0].valid_at = _NOW + timedelta(minutes=options["planning_interval_minutes"])
    assert not _owned_price_context(context, context.slots[0].valid_at, options)


def test_unrelated_comfort_priority_does_not_explain_vehicle_charging() -> None:
    schedule = replace(_decode(_reply(_action())), rationale="comfort")
    assert schedule.display_code({"vehicle"}, battery_evidence=False) == "device_actions"
    empty = replace(schedule, actions=())
    plan, _ = project(DryRunPlanner(_OPTIONS), _context(), empty, status="ai_accepted")
    assert plan.decision_audit["ai_rationale_code"] == "no_action"
    assert plan.summary == "The model proposed no device changes."


def test_elapsed_vehicle_priority_does_not_explain_local_preparation() -> None:
    context, options = powercalc_afternoon(_NOW + timedelta(hours=1))
    plan, _ = project(DryRunPlanner(options), context, _decode(_reply(_action())), status="ai_accepted")
    assert plan.decision_audit["ai_rationale_code"] == "local_tariff"
    assert "vehicle" not in plan.summary
    context.climate_inputs = {}
    ended, _ = project(DryRunPlanner(options), context, _decode(_reply(_action())), status="ai_accepted")
    assert ended.summary == "No proposed device changes remain."
    reserve = Schedule((), "battery_reserve")
    assert reserve.display_code(set(), battery_evidence=False) == "no_action"
    assert reserve.display_code(set(), battery_evidence=True) == "battery_reserve"


def test_elapsed_battery_priority_does_not_explain_export() -> None:
    window = _decode(_reply(_action())).actions[0]
    battery = replace(window, target="battery", operation="battery_profile", setting="arbitrage")
    export = replace(window, target="export", operation="export_limit", setting="disabled")
    schedule = Schedule((battery, export), "battery_reserve")
    assert schedule.display_code({"battery", "export"}, battery_evidence=True) == "battery_reserve"
    assert schedule.display_code({"export"}, battery_evidence=True) == "export_action"


@pytest.mark.parametrize("outcome", ["superseded", "accepted", "rejected", "resumed", "provider_change"])
def test_request_deadlines_after_two_provider_timeouts(monkeypatch, outcome) -> None:
    async def run():
        elapsed = 0
        replies = [ScheduleError("ai_timeout"), ScheduleError("ai_timeout"), _decode(_reply())]
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed, replies=replies)
        end = _NOW + timedelta(hours=2)

        options = _OPTIONS

        def consider(*, allowed=True):
            return runtime.consider(
                options[CONF_AI_PLANNING_PROVIDER],
                _context(),
                options,
                _TARGETS,
                end,
                utcnow(),
                request_allowed=allowed,
            )

        for elapsed in (0, 900):
            consider()
            assert not await runtime.async_wait_for_response()
            assert provider.await_count == 1 + elapsed // 900
        elapsed = 1800
        consider()
        assert not runtime.pending
        assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=45)
        if outcome == "provider_change":
            elapsed = 2100
            options = {**_OPTIONS, CONF_AI_PLANNING_PROVIDER: "ai_task.other"}
            consider()
            assert not runtime.pending
            assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=45)
        elapsed = 2700
        consider()
        assert await runtime.async_wait_for_response()
        if outcome == "superseded":
            assert runtime.consider("changed", _context(), _OPTIONS, _TARGETS, end, utcnow()) is None
            assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=75)
        elif outcome == "resumed":
            elapsed = 3599
            consider(allowed=False)
            elapsed = 3601
            runtime.accepted(consider().revision)
            assert runtime.wake_at(utcnow()) == runtime.published.expires
            elapsed = 3900
            assert runtime.wake_at(utcnow(), catch_up=True) == _NOW + timedelta(minutes=75)
        else:
            candidate = consider()
            assert candidate is not None
            if outcome in ("accepted", "provider_change"):
                runtime.accepted(candidate.revision)
            else:
                runtime.reject_projection(candidate, "ai_action_dwell", clear_provider_backoff=True)
            assert runtime.wake_at(utcnow()) == _NOW + timedelta(hours=1)
        assert provider.await_count == 3

    asyncio.run(run())


@pytest.mark.parametrize("reading", ["same", "changed", "stale", "missing", "late"])
def test_meter_renewal_requires_fresh_evidence_before_expiry(monkeypatch, reading) -> None:
    async def run():
        elapsed = 0
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        sample = SimpleNamespace(state="1200", attributes={"unit": "W"}, last_updated=_NOW - timedelta(seconds=30))
        manager = InputManager(
            SimpleNamespace(states={"sensor.load": sample}), {CONF_HOUSEHOLD_LOAD: "sensor.load"}, _OPTIONS
        )

        def consider():
            now = utcnow()
            context = replace(_context(), created_at=now)
            return runtime.consider(
                sample.state,
                context,
                _OPTIONS,
                _TARGETS,
                _NOW + timedelta(hours=1),
                now,
                projection_identity="stable",
                evidence=manager.ai_evidence(context, _TARGETS),
            )

        consider()
        original = await _publish_initial_response(runtime)
        assert original.expires == _NOW + timedelta(seconds=870)
        elapsed = 870 if reading == "late" else 840
        if reading != "stale":
            sample.last_updated = utcnow()
        if reading == "changed":
            sample.state = "1300"
        if reading == "missing":
            sample.state = "unavailable"
        checked = consider()
        if reading in ("same", "changed"):
            assert runtime.published is None
            assert not runtime.valid(original.revision, utcnow())
            assert checked.expires == original.schedule_until
            assert checked.meter_check_at == original.schedule_until
            assert not runtime.valid(checked.revision, utcnow(), published_only=True)
            runtime.accepted(checked.revision)
            assert runtime.valid(checked.revision, original.expires, published_only=True)
            assert not runtime.valid(checked.revision, original.schedule_until, published_only=True)
            assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=15)
        else:
            elapsed = 870
            assert consider() is None
            assert not runtime.valid(original.revision, utcnow(), published_only=True)
        provider.assert_awaited_once()
        elapsed = 900
        consider()
        await runtime.async_wait_for_response()
        assert provider.await_count == 2

    asyncio.run(run())


def test_shortening_interval_skips_elapsed_slots(monkeypatch) -> None:
    async def run():
        elapsed = 0
        runtime, utcnow, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)
        runtime.consider("initial", _context(), _OPTIONS, _TARGETS, end, utcnow())
        await _publish_initial_response(runtime)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 2}
        elapsed = 301
        runtime.consider("shorter", _context(), options, _TARGETS, end, utcnow())
        assert not runtime.pending
        assert runtime.wake_at(utcnow()) == _NOW + timedelta(minutes=6)
        elapsed = 360
        runtime.consider("shorter", _context(), options, _TARGETS, end, utcnow())
        assert await runtime.async_wait_for_response()
        assert provider.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("offline", [True, False])
def test_earlier_meter_deadline_fences_unchanged_watts_during_renewal(monkeypatch, offline):
    async def run():
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 1}

        def consider(evidence):
            return runtime.consider(
                "same", _context(), options, _TARGETS, end, now(), projection_identity="stable", evidence=evidence
            )

        consider(AIEvidence(meter_until=end))
        original = await _publish_initial_response(runtime)
        elapsed = 60
        expired = AIEvidence(meter_until=now())
        if offline:
            assert (
                runtime.offline_decision(
                    "same",
                    runtime.provider,
                    _TARGETS,
                    InputHealth.HEALTHY,
                    now(),
                    expired,
                )
                is None
            )
            provider.assert_awaited_once()
        else:
            assert consider(AIEvidence(meter_until=end)) is original
            assert runtime.pending
            assert consider(expired) is None
            assert not await runtime.async_wait_for_response()
            assert not runtime.valid(original.revision, now(), published_only=True)
            assert provider.await_count == 2

    asyncio.run(run())


def test_meter_renewal_retains_a_shorter_fixed_limit(monkeypatch):
    async def run():
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)
        meter = _NOW + timedelta(minutes=5)
        fixed = _NOW + timedelta(minutes=10)

        def consider(limit, sample):
            return runtime.consider(
                "same",
                _context(),
                _OPTIONS,
                _TARGETS,
                end,
                now(),
                projection_identity="stable",
                evidence=AIEvidence(limit, sample),
            )

        consider(end, meter)
        original = await _publish_initial_response(runtime)
        assert original.schedule_until > fixed
        elapsed = 60
        shortened = consider(fixed, meter)
        assert shortened.expires == meter
        assert shortened.schedule_until == fixed
        runtime.accepted(shortened.revision)
        for early_refresh in (120, 180, 239):
            elapsed = early_refresh
            assert consider(end, end) is shortened
            assert runtime.published is shortened
        elapsed = 240
        renewed = consider(end, end)
        assert renewed.expires == fixed
        provider.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("initial_age", [0, 30])
def test_one_minute_meter_refresh_uses_same_watts_report(monkeypatch, initial_age):
    async def run():
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        options = {**_OPTIONS, "load_recovery_max_age_minutes": 1}

        def consider(sample_at):
            return runtime.consider(
                "same",
                _context(),
                options,
                _TARGETS,
                _NOW + timedelta(hours=1),
                now(),
                projection_identity="stable",
                evidence=AIEvidence(meter_until=_NOW + timedelta(seconds=sample_at + 60)),
            )

        consider(-initial_age)
        elapsed = 20
        assert await runtime.async_wait_for_response()
        if not initial_age:
            runtime.accepted(runtime.decision.revision)
            assert runtime.wake_at(now()) == _NOW + timedelta(seconds=30)
            elapsed = 30
        checked = consider(15)
        assert checked.expires == _NOW + timedelta(seconds=75)
        runtime.accepted(checked.revision)
        assert runtime.wake_at(now()) == _NOW + timedelta(seconds=45)
        assert runtime.valid(checked.revision, _NOW + timedelta(seconds=65), published_only=True)
        provider.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("pending_meter", [80, None])
def test_meter_refresh_during_provider_call_preserves_independent_revisions(monkeypatch, pending_meter):
    async def run():
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        options = {**_OPTIONS, CONF_AI_PLANNING_REFRESH_INTERVAL: 1, CONF_AI_TIMEOUT_SECONDS: 120}
        end = _NOW + timedelta(hours=1)

        def consider(seconds):
            return runtime.consider(
                "same",
                _context(),
                options,
                _TARGETS,
                end,
                now(),
                projection_identity="stable",
                evidence=AIEvidence(meter_until=_NOW + timedelta(seconds=seconds) if seconds else None),
            )

        consider(80)
        original = await _publish_initial_response(runtime)
        elapsed = 60
        assert consider(pending_meter) is original
        assert runtime.pending
        elapsed = 70
        renewed = consider(130)
        assert not runtime.valid(original.revision, now())
        assert renewed.expires == _NOW + timedelta(seconds=130)
        assert renewed.schedule_until == original.schedule_until
        elapsed = 85
        assert await runtime.async_wait_for_response()
        reply = runtime.decision
        assert reply.revision != renewed.revision
        assert reply.expires == renewed.expires
        runtime.accepted(renewed.revision)
        assert runtime.published is renewed
        assert not runtime.valid(reply.revision, now(), published_only=True)
        runtime.accepted(reply.revision)
        assert runtime.published is reply
        assert provider.await_count == 2

    asyncio.run(run())


def test_same_watts_renew_a_superseded_draft_before_commit(monkeypatch):
    async def run():
        elapsed = 0
        runtime, now, provider = _timed_provider_runtime(monkeypatch, lambda: elapsed)
        end = _NOW + timedelta(hours=1)

        def consider(identity, meter):
            return runtime.consider(
                identity,
                _context(),
                _OPTIONS,
                _TARGETS,
                end,
                now(),
                projection_identity="stable",
                evidence=AIEvidence(meter_until=_NOW + timedelta(seconds=meter)),
            )

        consider("initial", 120)
        original = await _publish_initial_response(runtime)
        elapsed = 30
        draft = consider("changed", 150)
        elapsed = 95
        retry = consider("changed", 210)
        assert retry.expires == _NOW + timedelta(seconds=210)
        assert retry.schedule_until == original.schedule_until
        assert retry.revision != draft.revision
        runtime.accepted(draft.revision)
        assert runtime.published is None
        runtime.accepted(retry.revision)
        assert runtime.published is retry
        provider.assert_awaited_once()

    asyncio.run(run())


def test_battery_export_advice_cannot_add_operations():
    request = instructions(
        _context(), {**_OPTIONS, "enphase_battery_export_control_enabled": True, "battery_wear_cost": 0.03}, _TARGETS
    )
    assert request_snapshot(request)["battery_export"]["advisory_only"]
    imports = instructions(_context(), {**_OPTIONS, "enphase_battery_import_control_enabled": True}, _TARGETS)
    assert request_snapshot(imports)["battery_import"]["advisory_only"]
    assert request_snapshot(request)["battery"]["usable_capacity_kwh"] == DEFAULT_OPTIONS["battery_usable_capacity_kwh"]
    with pytest.raises(ScheduleError):
        _decode(_reply({**_action(), "operation": "battery_export"}))


@pytest.mark.parametrize("charging", [True, False])
def test_retained_charge_credits_only_energy_to_target(charging):
    from custom_components.ha_energy_planner.battery_export import _delivery_slots

    context = _context()
    context.ev_charging = charging
    context.ev_evidence["ai_reserved_ev_kw"] = 7.0
    context.ev_target_soc_percent = 41
    end = _NOW + timedelta(minutes=17)
    _, projected = project(
        DryRunPlanner(_OPTIONS),
        context,
        _decode(_reply()),
        status="ai_accepted",
        active_ends={"vehicle": end},
    )
    assert projected.slots[0].projected_ev_load_kw == 7
    energy = sum(
        slot.expected_ev_load_kw * (slot.end_at - slot.valid_at).total_seconds() / 3600
        for slot in _delivery_slots(projected.slots, [], 5)
        if slot.valid_at < end
    )
    assert energy == pytest.approx(0.5 if charging else 0)


@pytest.mark.parametrize("gap", [0, 15])
def test_retained_charge_prefix_survives_new_allocation(gap):
    from custom_components.ha_energy_planner.battery_export import _delivery_slots

    context = _context()
    planner = DryRunPlanner(_OPTIONS)
    original, _ = project(planner, context, _decode(_reply(_action())), status="ai_accepted")
    owned = {"vehicle": {"end": _action()["end"], "intent": control_signature(original.actions[0])}} if not gap else {}
    context.ev_charging = True
    context.ev_evidence["ai_reserved_ev_kw"] = 7.0
    end = _NOW + timedelta(minutes=7)
    start = end + timedelta(minutes=gap)
    schedule = _decode(
        _reply({**_action(), "start": start.isoformat(), "end": (_NOW + timedelta(minutes=50)).isoformat()})
    )
    plan, projected = project(
        planner,
        context,
        schedule,
        status="ai_response_ready",
        new_response=True,
        active_windows=owned,
        active_ends={"vehicle": end if gap else _NOW + timedelta(minutes=35)},
    )
    slots = list(_delivery_slots(projected.slots, plan.actions, 5))
    assert any(slot.end_at == end and slot.expected_ev_load_kw == 7 for slot in slots)
    assert all(slot.expected_ev_load_kw == 0 for slot in slots if end <= slot.valid_at < start)
    assert any(slot.valid_at == start and slot.expected_ev_load_kw > 0 for slot in slots)


def test_local_schedule_manager_projects_authorised_self_consumption():
    context = _context()
    context.current_enphase_profile = context.enphase_ai_profile = "AI"
    context.enphase_self_consumption_profile = "Self"
    context.ev_connected = False
    context.battery_export_evidence.update(schedule_ready=["cfg"], load_excludes_ev=True, load_excludes_hvac=True)
    for slot in context.slots:
        slot.import_price = -1.0
    options = {
        **_OPTIONS,
        CONF_DRY_RUN: False,
        CONF_ENPHASE_CONTROL_ENABLED: True,
        "enphase_battery_import_control_enabled": True,
        "battery_charge_enabled": True,
    }
    assert "battery_profile" not in permitted_targets(context, options)
    plan, projected = project(DryRunPlanner(options), context, _decode(_reply()), status="ai_accepted")
    assert projected.current_enphase_profile == "AI"
    assert not projected.battery_export_evidence.get("profile_conflict")
    assert plan.decision_audit["battery_export"]["windows"][0]["operation"] == "cfg"
    assert not any(action.asset == ActionAsset.ENPHASE for action in plan.actions)
