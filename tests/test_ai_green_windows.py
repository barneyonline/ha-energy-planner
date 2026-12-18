"""Green EV actions use bounded provider windows and durable local release."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_schedule_test_helpers import request_snapshot
from test_ai_schedule import _NOW, _OPTIONS, _reply
from test_ev_modes import AUTO, CAP, GREEN, GREEN_OPERATION, context, store

from custom_components.ha_energy_planner.ai_ownership import (
    acquisition_rejection,
    active_ends,
    async_continue_end,
    async_finish_ends,
    async_release_vehicle_window,
    async_reserve_end,
    control_windows,
)
from custom_components.ha_energy_planner.ai_projection import permitted_targets, project
from custom_components.ha_energy_planner.ai_schedule import ScheduleError, decode_schedule, instructions
from custom_components.ha_energy_planner.const import AI_CONTINUATION, AI_END, AI_WINDOW
from custom_components.ha_energy_planner.models import ActionAsset
from custom_components.ha_energy_planner.planner import DryRunPlanner


def _at(minutes):
    return _NOW + timedelta(minutes=minutes)


def _schedule(*windows):
    return decode_schedule(
        _reply(*[
            {"target": "vehicle", "operation": op, "start": _at(start).isoformat(), "end": _at(end).isoformat()}
            for op, start, end in windows
        ]),
        targets={GREEN_OPERATION: "vehicle", "charge_ev": "vehicle"}, start=_NOW, end=_at(60),
    )


def _project(ctx, schedule, **kwargs):
    return project(DryRunPlanner(_OPTIONS), ctx, schedule, status=kwargs.pop("status", "ai_accepted"), **kwargs)[0]


def test_refresh_binds_original_window_and_rechecks_full_new_hold_at_dispatch():
    ctx = context(green_hold_until=_at(4).isoformat())
    ctx.ev_charging = True
    ctx.ev_session_generation = 4
    ctx.created_at = _at(10)
    schedule = _schedule((GREEN_OPERATION, 0, 50))
    action = _project(ctx, schedule).next_action
    desired = action.desired_state
    assert action.execute_not_before == _at(10)
    assert desired[AI_WINDOW] == _NOW.isoformat()
    assert desired[AI_END] == desired["allocation_run_end"] == _at(50).isoformat()
    assert desired["ai_vehicle_session"] == 4
    assert desired["green_adjustment"]
    assert acquisition_rejection(action, _at(19), _OPTIONS) is None
    assert acquisition_rejection(action, _at(19) + timedelta(seconds=1), _OPTIONS) == "ai_action_dwell"
    assert acquisition_rejection(action, _at(20) - timedelta(seconds=15), _OPTIONS) == "ai_action_dwell"
    local = replace(action, desired_state={k: v for k, v in desired.items() if k != AI_END})
    assert acquisition_rejection(local, _at(19), _OPTIONS) is None
    assert acquisition_rejection(local, _at(19) + timedelta(seconds=1), _OPTIONS) == "ev_allocation_expired"
    ctx.created_at = _at(21)
    with pytest.raises(ScheduleError, match="ai_ev_dwell"):
        _project(ctx, schedule)


def test_manual_hold_cannot_be_replaced_during_an_enphase_restart():
    ctx = context(AUTO, green_hold_until=_at(20).isoformat(), external_hold=True)
    for operation in ("charge_ev", GREEN_OPERATION):
        with pytest.raises(ScheduleError, match="ai_control_window_reserved"):
            _project(ctx, _schedule((operation, 0, 55)))
    ctx.ev_evidence["vehicle_mode"] = GREEN
    assert not _project(ctx, None, status="ai_timeout").actions


def test_provider_outage_fallback_waits_for_the_configured_dwell():
    planner = DryRunPlanner(dict(_OPTIONS, ev_min_dwell_minutes=60, green_hold_minutes=30))
    ctx = context()
    ctx.slots = ctx.slots[:7]
    plan, _ = project(planner, ctx, None, status="ai_timeout")
    assert plan.next_action.desired_state["vehicle_mode"] == GREEN
    assert not plan.next_action.desired_state["charging_required_now"]


def test_provider_receives_effective_hold_and_anonymous_capacity():
    ctx = context()
    ctx.current_battery_soc_percent = None
    options = dict(_OPTIONS, ev_min_dwell_minutes=45)
    snapshot = request_snapshot(instructions(ctx, options, permitted_targets(ctx, options)))
    assert snapshot["ev"]["green"]["minimum_minutes"] == 45
    assert snapshot["allowed_operations"] == {GREEN_OPERATION: "vehicle"}
    assert snapshot["forecast"][0][-1] == pytest.approx(4.6)
    assert snapshot["forecast"][4][-1] == 0
    assert all(len(row) == len(snapshot["slot_fields"]) for row in snapshot["forecast"])
    ctx.ev_evidence.update(ai_owned_until={"vehicle": _at(2).isoformat()}, green_hold_until=_at(20).isoformat())
    constrained = request_snapshot(instructions(ctx, _OPTIONS, permitted_targets(ctx, _OPTIONS)))
    assert constrained["ev"]["green"]["current_feasible_kw"] == 0
    assert constrained["forecast"][4][-1] == pytest.approx(4.6)


def test_window_allows_a_target_stop_but_rejects_an_unexplained_short_lease(monkeypatch):
    from custom_components.ha_energy_planner import ai_projection

    ctx = context()
    ctx.ev_target_soc_percent = 41
    schedule = _schedule((GREEN_OPERATION, 0, 55))
    action = _project(ctx, schedule).next_action
    assert action.desired_state["allocation_run_end"] < action.desired_state[AI_END]
    action.desired_state["optimization"]["estimated_completion"] = None
    monkeypatch.setattr(ai_projection, "mode_action", lambda *_args, **_kwargs: action)
    with pytest.raises(ScheduleError, match="ai_ev_power_unavailable"):
        _project(ctx, schedule)


def test_second_window_cannot_reacquire_a_ready_vehicle():
    ctx = context(AUTO)
    ctx.ev_target_soc_percent = 41
    with pytest.raises(ScheduleError, match="ai_ev_target_reached_or_invalid"):
        _project(ctx, _schedule(("charge_ev", 0, 15), (GREEN_OPERATION, 30, 60)))
    ctx.current_ev_soc_percent = 41
    ctx.ev_evidence["vehicle_mode"] = GREEN
    assert not _project(ctx, _schedule()).actions
    assert not _project(ctx, _schedule(), status="ai_timeout").actions
    assert not _project(ctx, None, status="ai_invalid_response").actions


def _executor():
    saved = store()
    saved.async_save_ownership = lambda value: saved._async_set_if_changed("ownership", value)
    return SimpleNamespace(store=saved, options=_OPTIONS, async_restore_device_control=AsyncMock())


def test_refresh_and_provider_loss_cannot_reallocate_or_extend_green_power():
    async def run():
        executor = _executor()
        ctx = context(AUTO)
        schedule = _schedule((GREEN_OPERATION, 0, 45))
        action = _project(ctx, schedule).next_action
        assert await async_reserve_end(executor, action, _NOW)
        executor.store.async_flush.assert_awaited_once()
        ownership = executor.store.data["ownership"]
        ownership["ev_smart_charging_command_entity_id"] = "switch.charger"
        windows = control_windows(ownership)
        assert windows["vehicle"]["intent"]["vehicle_mode"] == GREEN
        authority = dict(active_ends=active_ends(ownership), active_windows=windows)
        ctx.created_at = _at(15)
        ctx.ev_charging = True
        ctx.ev_evidence.update(ai_reserved_ev_kw=4.6, power_capability=replace(CAP, current=20))
        retained = _project(ctx, schedule, **authority)
        assert not retained.actions
        assert retained.device_plans["ev"]["ai_readiness"]["projected_soc_percent"] == pytest.approx(
            40 + 4.6 * 0.5 * _OPTIONS["ev_soc_per_kwh"]
        )
        with pytest.raises(ScheduleError, match="ai_control_window_reserved"):
            _project(ctx, _schedule((GREEN_OPERATION, 15, 60)), new_response=True, **authority)
        action.desired_state[AI_CONTINUATION] = action.desired_state[AI_END]
        action.desired_state[AI_END] = _at(60).isoformat()
        assert not await async_continue_end(executor, action, now=lambda: ctx.created_at, current=lambda: True)
        ctx.ev_evidence["vehicle_mode"] = GREEN
        assert not _project(ctx, None, status="ai_timeout", **authority).actions
        await async_finish_ends(executor, _at(44), ctx)
        executor.async_restore_device_control.assert_not_awaited()
        await async_finish_ends(executor, _at(45), ctx)
        executor.async_restore_device_control.assert_awaited_once_with(ActionAsset.EV, "ai_control_window_ended")

    asyncio.run(run())


def test_mode_change_expires_only_vehicle_and_keeps_failed_release_due():
    async def run():
        executor = _executor()
        await async_release_vehicle_window(executor, _NOW)
        action = _project(context(AUTO), _schedule(("charge_ev", 0, 45))).next_action
        assert await async_reserve_end(executor, action, _NOW)
        ownership = executor.store.data["ownership"]
        ownership["ev_smart_charging_command_entity_id"] = "switch.charger"
        ownership["ai_control_ends"]["daikin"] = {"end": _at(55).isoformat()}
        await async_release_vehicle_window(executor, _at(10))
        executor.async_restore_device_control.assert_awaited_once()
        assert active_ends(executor.store.data["ownership"]) == {"vehicle": _at(10), "climate": _at(55)}
        executor.store.data["ownership"].pop("ev_smart_charging_command_entity_id")
        await async_release_vehicle_window(executor, _at(11))
        assert active_ends(executor.store.data["ownership"]) == {"climate": _at(55)}

    asyncio.run(run())


@pytest.mark.parametrize("mode", [AUTO, GREEN])
def test_owned_green_window_ends_on_shortfall_only_after_hold(mode):
    async def run():
        executor = _executor()
        ctx = context(mode)
        action = _project(ctx, _schedule((GREEN_OPERATION, 0, 45))).next_action
        assert await async_reserve_end(executor, action, _NOW)
        executor.store.data["ownership"]["ev_smart_charging_command_entity_id"] = "switch.charger"
        ctx.ev_charging = True
        ctx.ev_evidence.update(green_hold_until=_at(30).isoformat(), green_deficit_kw=1)
        await async_finish_ends(executor, _at(29), ctx)
        executor.async_restore_device_control.assert_not_awaited()
        await async_finish_ends(executor, _at(30), ctx)
        executor.async_restore_device_control.assert_awaited_once_with(ActionAsset.EV, "ai_control_window_ended")

    asyncio.run(run())
